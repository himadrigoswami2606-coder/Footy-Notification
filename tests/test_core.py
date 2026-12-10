"""Unit tests for Sofascore storage, overrides, event diffing, and URL import."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import DEFAULT_EVENT_SOUNDS, DEFAULT_NOTIFY_PREFS
from app.events import cross_provider_match_sig, diff_match_events
from app.providers.base import MatchSummary
from app.providers.sofascore import SofascoreProvider
from app.scheduler import resolve_toggle_for_follows
from app.sounds import delete_custom_sound, ensure_sounds, list_all_sounds, resolve_sound_file, resolve_sound_wav, save_custom_sound
from app.storage import Storage
from app.web_ui.server import parse_sofascore_url


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.storage = Storage(self.db_path)

    def tearDown(self) -> None:
        self.storage.close()
        self.tmp.cleanup()

    def test_default_toggles_and_overrides(self) -> None:
        s = self.storage.get_settings()
        prefs = s["notify_prefs"]
        self.assertEqual(set(prefs.keys()), set(DEFAULT_NOTIFY_PREFS.keys()))
        self.assertFalse(prefs["fb_yellow_cards"])
        self.assertFalse(prefs["cr_boundaries"])
        self.assertTrue(prefs["fb_goals"])
        self.assertTrue(prefs["cr_wickets"])

        league_f = self.storage.add_follow("sofascore", "league", "17", "Premier League", overrides={"fb_yellow_cards": False})
        team_f = self.storage.add_follow("sofascore", "team", "35", "Man United", overrides={"fb_yellow_cards": True})
        match_f = self.storage.add_follow("sofascore", "match", "999", "Man United vs Arsenal", overrides={"fb_yellow_cards": False})

        self.assertTrue(resolve_toggle_for_follows("fb_yellow_cards", prefs, [league_f, team_f]))
        self.assertFalse(resolve_toggle_for_follows("fb_yellow_cards", prefs, [league_f, team_f, match_f]))

    def test_sofascore_football_events_and_seeding(self) -> None:
        m = MatchSummary(
            provider="sofascore",
            match_id="1001",
            sport="football",
            league_id="17",
            league_name="Premier League",
            home_id="35",
            home_name="Man United",
            away_id="42",
            away_name="Arsenal",
            start_ts=1700000000,
            status_type="inprogress",
            status_desc="1st half",
            home_score="1",
            away_score="0",
            url="https://www.sofascore.com/event/1001",
        )
        inc_goal1 = {
            "id": 1,
            "incidentType": "goal",
            "time": 12,
            "isHome": True,
            "homeScore": 1,
            "awayScore": 0,
            "player": {"id": 10, "name": "Bruno Fernandes"},
            "assist1": {"name": "Amad Diallo"},
        }
        evs, st = diff_match_events(m, {"event": {"status": {"type": "inprogress", "description": "1st half"}}, "incidents": [inc_goal1]}, None)
        self.assertEqual(evs, [])

        inc_goal2 = {
            "id": 2,
            "incidentType": "goal",
            "time": 62,
            "isHome": False,
            "homeScore": 1,
            "awayScore": 1,
            "player": {"id": 20, "name": "Bukayo Saka"},
            "assist1": {"name": "Martin Odegaard"},
        }
        inc_rc = {
            "id": 3,
            "incidentType": "card",
            "incidentClass": "yellowRed",
            "time": 75,
            "isHome": True,
            "player": {"id": 30, "name": "Casemiro"},
        }
        inc_var = {
            "id": 4,
            "incidentType": "varDecision",
            "time": 80,
            "confirmed": False,
            "reason": "Offside",
            "isHome": True,
            "player": {"name": "Rasmus Hojlund"},
        }
        evs2, _ = diff_match_events(
            m,
            {
                "event": {"status": {"type": "inprogress", "description": "2nd half"}, "homeScore": {"current": 1}, "awayScore": {"current": 1}},
                "incidents": [inc_var, inc_rc, inc_goal2, inc_goal1],
            },
            st,
        )
        keys = [e.toggle_key for e in evs2]
        self.assertIn("fb_goals", keys)
        self.assertIn("fb_var_disallowed", keys)
        self.assertIn("fb_red_cards", keys)
        goal_ev = next(e for e in evs2 if "GOAL !!" in e.title)
        self.assertIn("62' GOAL !! Arsenal", goal_ev.title)
        self.assertIn("⚽ Bukayo Saka", goal_ev.body)
        self.assertIn("Martin Odegaard", goal_ev.body)
        self.assertIn("Man United 1-[1] Arsenal", goal_ev.body)

        self.assertTrue(self.storage.mark_event_seen(goal_ev.dedupe_key, "sofascore", "1001", "fb_goals"))
        self.assertFalse(self.storage.mark_event_seen(goal_ev.dedupe_key, "sofascore", "1001", "fb_goals"))

    def test_sound_pack_generation_and_defaults(self) -> None:
        ensure_sounds()
        self.assertNotEqual(DEFAULT_EVENT_SOUNDS["fb_goals"], DEFAULT_EVENT_SOUNDS["fb_red_cards"])
        self.assertNotEqual(DEFAULT_EVENT_SOUNDS["fb_goals"], DEFAULT_EVENT_SOUNDS["fb_var_disallowed"])
        for sid in ("goal_anthem", "red_card_buzzer", "var_disallowed", "whistle_kickoff", "wicket_strike"):
            wav = resolve_sound_wav(sid)
            self.assertIsNotNone(wav)
            self.assertTrue(wav.exists())
            self.assertGreater(wav.stat().st_size, 1000)

        sample_wav = resolve_sound_wav("soft_ping").read_bytes()
        saved = save_custom_sound("my_1sec_clip.wav", sample_wav, custom_label="Goal Horn Test")
        try:
            self.assertTrue(saved["id"].startswith("custom:"))
            all_ids = {x["id"] for x in list_all_sounds()}
            self.assertIn(saved["id"], all_ids)
            resolved = resolve_sound_file(saved["id"])
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved[1], "audio/wav")
        finally:
            self.assertTrue(delete_custom_sound(saved["id"]))

    def test_poll_interval_6s_floor_and_fast_live_merge(self) -> None:
        saved = self.storage.update_settings({"poll_interval_sec": 4})
        self.assertEqual(saved["poll_interval_sec"], 4)
        saved_low = self.storage.update_settings({"poll_interval_sec": 1})
        self.assertEqual(saved_low["poll_interval_sec"], 3)

        import time
        from app.notifier import WindowsToastNotifier
        from app.scheduler import SmartScheduler
        sched = SmartScheduler(self.storage, WindowsToastNotifier(), SofascoreProvider())
        follows = [self.storage.add_follow("sofascore", "team", "40655", "East Bengal FC")]
        m1 = MatchSummary("sofascore", "555", "football", "1900", "ISL", "40655", "East Bengal FC", "99", "Mohun Bagan", 1700000000, "inprogress", "1st half", "0", "0")
        sig1 = cross_provider_match_sig(m1)
        changed1 = sched._merge_live_feed([m1], follows)
        self.assertIn(sig1, changed1)
        # Same score/status -> no detail re-poll needed immediately
        changed2 = sched._merge_live_feed([m1], follows)
        self.assertEqual(changed2, set())
        # Score updates -> triggers instant detail poll
        m2 = MatchSummary("sofascore", "555", "football", "1900", "ISL", "40655", "East Bengal FC", "99", "Mohun Bagan", 1700000000, "inprogress", "2nd half", "1", "0")
        sig2 = cross_provider_match_sig(m2)
        changed3 = sched._merge_live_feed([m2], follows)
        self.assertIn(sig2, changed3)

        # Verify schedule is preserved if Sofascore enters 403 block AND failover returns empty
        sched.espn.fetch_matches_for_follows = lambda _follows: []
        sched.fotmob.fetch_matches_for_follows = lambda _follows, **_kw: []
        sched._tracked[sig2] = m2
        sched.sofascore._backoff_until = time.time() + 600
        sched._sync_schedule(follows)
        self.assertIn(sig2, sched._tracked)

    def test_richer_football_aggregate_shootout_and_cricket_rrr_bowler(self) -> None:
        # Football 2-leg aggregate + shootout
        m_fb = MatchSummary("sofascore", "7001", "football", "7", "Champions League", "1", "Real Madrid", "2", "Bayern", 1700000000, "inprogress", "2nd half", "1", "0")
        _, st0 = diff_match_events(m_fb, {"event": {"status": {"type": "notstarted", "description": "Not started"}}, "incidents": []}, None)
        evs_fb, _ = diff_match_events(
            m_fb,
            {
                "event": {
                    "status": {"type": "inprogress", "description": "Penalties"},
                    "homeScore": {"current": 2, "aggregated": 4, "penalties": 4},
                    "awayScore": {"current": 1, "aggregated": 3, "penalties": 3},
                },
                "incidents": [
                    {"id": 91, "incidentType": "penaltyShootout", "incidentClass": "scored", "isHome": True, "homeScore": 4, "awayScore": 3, "player": {"id": 8, "name": "Jude Bellingham"}},
                    {"id": 90, "incidentType": "goal", "time": 88, "isHome": True, "homeScore": 2, "awayScore": 1, "player": {"id": 7, "name": "Joselu"}},
                ],
            },
            st0,
        )
        goal_ev = next(e for e in evs_fb if e.toggle_key == "fb_goals")
        self.assertIn("Agg: 4-3", goal_ev.body)
        ps_ev = next(e for e in evs_fb if e.toggle_key == "fb_extra_time_penalties" and "Shootout" in e.title)
        self.assertIn("Pens: 4-3", ps_ev.body)

        # Cricket IPL T20 chase: bowler figures + RRR
        m_cr = MatchSummary("sofascore", "8001", "cricket", "100", "IPL", "10", "MI", "20", "CSK", 1700000000, "inprogress", "2nd Inning", "180/6", "140/3")
        _, cst0 = diff_match_events(m_cr, {"event": {"status": {"type": "notstarted", "description": "Not started"}}, "innings": []}, None)
        evs_cr, _ = diff_match_events(
            m_cr,
            {
                "event": {"status": {"type": "inprogress", "description": "2nd Inning"}, "tournament": {"name": "IPL"}},
                "innings": [
                    {"number": 1, "battingTeam": {"name": "MI"}, "score": 180, "wickets": 6, "overs": "20", "battingLine": []},
                    {
                        "number": 2,
                        "battingTeam": {"name": "CSK"},
                        "score": 140,
                        "wickets": 3,
                        "overs": "16.0",
                        "bowlingLine": [{"playerName": "J Bumrah", "over": "3.2", "run": 18, "wicket": 2}],
                        "battingLine": [
                            {
                                "player": {"id": 12, "shortName": "R Gaikwad"},
                                "score": 64,
                                "balls": 40,
                                "fours": 6,
                                "sixes": 3,
                                "wicketTypeName": "Bowled",
                                "wicketBowlerName": "J Bumrah",
                            }
                        ],
                    },
                ],
            },
            cst0,
        )
        wkt_ev = next(e for e in evs_cr if e.toggle_key == "cr_wickets")
        self.assertIn("2/18, 3.2 ov", wkt_ev.body)
        self.assertIn("Need 41 off 24b", wkt_ev.body)
        self.assertIn("RRR 10.25", wkt_ev.body)

    def test_logo_hbitmap_and_pre_kickoff_digest(self) -> None:
        import ctypes
        import time
        import app.logos as logos_mod
        from app.icons import _build_png
        from app.logos import LogoManager
        from app.notifier import WindowsToastNotifier
        from app.scheduler import SmartScheduler

        ss = SofascoreProvider()
        orig_dir = logos_mod.LOGOS_DIR
        logos_mod.LOGOS_DIR = Path(self.tmp.name) / "logos"
        try:
            lm = LogoManager(ss)
            self.assertGreaterEqual(logos_mod.MAX_CACHED_LOGOS, 500)
            self.assertEqual(
                lm._url_for_team_id("fm_8037"),
                "https://images.fotmob.com/image_resources/logo/teamlogo/8037.png",
            )
            self.assertEqual(
                lm._url_for_team_id("espn_360"),
                "https://a.espncdn.com/i/teamlogos/soccer/500/360.png",
            )
            self.assertEqual(
                lm._url_for_team_id("cb_776202"),
                "https://static.cricbuzz.com/a/img/v1/72x72/i1/c776202/i.jpg",
            )
            lm._logo_path("40655").write_bytes(_build_png(32))
            lm._logo_path("35").write_bytes(_build_png(32))
            hbmp = lm.build_match_hbitmap("40655", "35")
            self.assertIsNotNone(hbmp)
            ctypes.windll.gdi32.DeleteObject(hbmp)
        finally:
            logos_mod.LOGOS_DIR = orig_dir

        # Pre-kickoff 15m reminder & daily digest dedupe
        sched = SmartScheduler(self.storage, WindowsToastNotifier(), ss, logo_manager=lm)
        follows = [self.storage.add_follow("sofascore", "team", "40655", "East Bengal FC")]
        now = time.time()
        from datetime import datetime
        today_noon = int(datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp())
        m_soon = MatchSummary("sofascore", "9001", "football", "1900", "ISL", "40655", "East Bengal FC", "99", "Mohun Bagan", int(now + 600), "notstarted", "Not started")
        m_today = MatchSummary("sofascore", "9002", "football", "1900", "ISL", "40655", "East Bengal FC", "99", "Mohun Bagan", today_noon, "notstarted", "Not started")
        settings = self.storage.get_settings()
        settings["mute_until"] = 0
        settings["digest_hour"] = 0
        sent: list[str] = []
        sched.notifier.send = lambda **kw: sent.append(kw["title"])
        sched._check_pre_kickoff_reminders([m_soon], follows, settings, now)
        sched._check_pre_kickoff_reminders([m_soon], follows, settings, now)
        sched._check_morning_digest([m_today], settings)
        sched._check_morning_digest([m_today], settings)
        self.assertEqual(len([t for t in sent if "Starting in" in t]), 1)
        self.assertEqual(len([t for t in sent if "Today's Matchday" in t]), 1)

        # Verify get_status_snapshot returns all upcoming matches (>20) across 7 days
        for idx in range(25):
            um = MatchSummary("fotmob", f"u_{idx}", "football", "17", "Premier League", f"h{idx}", f"Team {idx}", f"a{idx}", "Manchester United", int(now) + 3600 + idx * 100, "notstarted", "Not started", "", "")
            sched._tracked[cross_provider_match_sig(um)] = um
        self.assertGreaterEqual(len(sched.get_status_snapshot()["upcoming_matches"]), 25)

    def test_instant_goal_then_scorer_in_place_update(self) -> None:
        m = MatchSummary(
            provider="sofascore",
            match_id="3003",
            sport="football",
            league_id="1900",
            league_name="Indian Super League",
            home_id="1",
            home_name="Mohun Bagan",
            away_id="2",
            away_name="Bengaluru FC",
            start_ts=1700000000,
            status_type="notstarted",
            status_desc="Not started",
            home_score="0",
            away_score="0",
            minute_display="0'",
            url="https://www.sofascore.com/event/3003",
        )
        _, st0 = diff_match_events(m, {"event": {"status": {"type": "notstarted", "description": "Not started"}}, "incidents": []}, None)

        m.status_type = "inprogress"
        m.minute_display = "90+2'"
        evs1, st1 = diff_match_events(
            m,
            {"event": {"status": {"type": "inprogress", "description": "2nd half"}, "homeScore": {"current": 0}, "awayScore": {"current": 1}}, "incidents": []},
            st0,
        )
        instant_goals = [e for e in evs1 if e.toggle_key == "fb_goals"]
        self.assertEqual(len(instant_goals), 1)
        self.assertFalse(instant_goals[0].silent_update)
        self.assertEqual(instant_goals[0].toast_tag, "g_0_1")
        self.assertEqual(instant_goals[0].title, "90+2' GOAL !! Bengaluru FC")
        self.assertEqual(instant_goals[0].body, "Mohun Bagan 0-[1] Bengaluru FC")

        inc_scorer = {
            "id": 777,
            "incidentType": "goal",
            "time": 90,
            "addedTime": 2,
            "isHome": False,
            "homeScore": 0,
            "awayScore": 1,
            "player": {"id": 99, "name": "Sunil Chhetri"},
            "assist1": {"name": "Suresh Wangjam"},
        }
        evs2, st2 = diff_match_events(
            m,
            {"event": {"status": {"type": "inprogress", "description": "2nd half"}, "homeScore": {"current": 0}, "awayScore": {"current": 1}}, "incidents": [inc_scorer]},
            st1,
        )
        scorer_updates = [e for e in evs2 if e.toggle_key == "fb_goals"]
        self.assertEqual(len(scorer_updates), 1)
        self.assertTrue(scorer_updates[0].silent_update)
        self.assertEqual(scorer_updates[0].toast_tag, instant_goals[0].toast_tag)
        self.assertEqual(scorer_updates[0].title, "90+2' GOAL !! Bengaluru FC")
        self.assertIn("⚽ Sunil Chhetri", scorer_updates[0].body)
        self.assertIn("Mohun Bagan 0-[1] Bengaluru FC", scorer_updates[0].body)

        evs3, _ = diff_match_events(
            m,
            {"event": {"status": {"type": "inprogress", "description": "2nd half"}, "homeScore": {"current": 0}, "awayScore": {"current": 1}}, "incidents": [inc_scorer]},
            st2,
        )
        self.assertEqual(evs3, [])

    def test_cricket_wickets_milestones_and_target(self) -> None:
        m = MatchSummary(
            provider="sofascore",
            match_id="2002",
            sport="cricket",
            league_id="99",
            league_name="Ranji Trophy",
            home_id="1",
            home_name="Bengal",
            away_id="2",
            away_name="Mumbai",
            start_ts=1700000000,
            status_type="notstarted",
            status_desc="Not started",
            url="https://www.sofascore.com/event/2002",
        )
        evs0, st0 = diff_match_events(m, {"event": {"status": {"type": "notstarted", "description": "Not started"}}, "innings": []}, None)
        self.assertEqual(evs0, [])

        m.status_type = "inprogress"
        details1 = {
            "event": {"status": {"type": "inprogress", "description": "1st Inning"}, "tossWonByTeam": {"name": "Bengal"}, "tossDecision": "bat"},
            "innings": [
                {
                    "number": 1,
                    "battingTeam": {"name": "Bengal"},
                    "score": 142,
                    "wickets": 4,
                    "overs": "16.3",
                    "battingLine": [
                        {
                            "player": {"id": 501, "shortName": "A Majumdar"},
                            "score": 52,
                            "balls": 34,
                            "fours": 6,
                            "sixes": 2,
                            "wicketTypeName": "Caught",
                            "wicketBowlerName": "S Thakur",
                            "wicketCatchPlayer": "A Rahane",
                        }
                    ],
                }
            ],
        }
        evs1, _ = diff_match_events(m, details1, st0)
        toggles = {e.toggle_key for e in evs1}
        self.assertIn("cr_toss_xi", toggles)
        self.assertIn("cr_start", toggles)
        self.assertIn("cr_wickets", toggles)
        self.assertIn("cr_milestones", toggles)
        wkt = next(e for e in evs1 if e.toggle_key == "cr_wickets")
        self.assertIn("142/4 (16.3 ov)", wkt.title)
        self.assertIn("A Majumdar", wkt.body)

    def test_sofascore_url_importer(self) -> None:
        r = parse_sofascore_url("https://www.sofascore.com/team/football/east-bengal-fc/40655", SofascoreProvider())
        self.assertIsNotNone(r)
        self.assertEqual(r.provider, "sofascore")
        self.assertEqual(r.entity_type, "team")
        self.assertEqual(r.entity_id, "40655")
        self.assertEqual(r.name.lower(), "east bengal fc")

    def test_3source_cross_provider_dedupe_and_failover(self) -> None:
        from app.notifier import WindowsToastNotifier
        from app.scheduler import SmartScheduler

        m_ss = MatchSummary("sofascore", "ss1", "football", "7", "Champions League", "1", "Internazionale", "2", "Bodø/Glimt", 1700000000, "inprogress", "1st half", "0", "0")
        m_es = MatchSummary("espn", "es1", "football", "uefa.champions", "UEFA Champions League", "espn_1", "Inter", "espn_2", "Bodo/Glimt", 1700000000, "inprogress", "1st half", "0", "0")
        m_fm = MatchSummary("fotmob", "fm1", "football", "42", "Champions League", "f1", "FC Inter", "f2", "FK Bodo/Glimt", 1700000000, "inprogress", "1st half", "0", "0")

        sig_ss = cross_provider_match_sig(m_ss)
        sig_es = cross_provider_match_sig(m_es)
        sig_fm = cross_provider_match_sig(m_fm)
        self.assertEqual(sig_ss, sig_es)
        self.assertEqual(sig_ss, sig_fm)

        # Scheduler dedupe keeps a single canonical match (default priority: fotmob > espn > sofascore)
        sched = SmartScheduler(self.storage, WindowsToastNotifier(), SofascoreProvider())
        dest = sched._dedupe_into_map([m_es, m_fm, m_ss])
        self.assertEqual(len(dest), 1)
        self.assertEqual(dest[sig_ss].provider, "fotmob")

        dest2 = sched._dedupe_into_map([m_ss, m_es])
        self.assertEqual(len(dest2), 1)
        self.assertEqual(dest2[sig_ss].provider, "espn")

        dest3 = sched._dedupe_into_map([m_es, m_fm, m_ss], prio_map={"sofascore": 0, "fotmob": 1, "espn": 2})
        self.assertEqual(dest3[sig_ss].provider, "sofascore")

        # Initial states at 0-0
        _, st_ss = diff_match_events(m_ss, {"event": {"status": {"type": "inprogress", "description": "1st half"}}, "incidents": []}, None)
        _, st_es = diff_match_events(
            m_es,
            {
                "header": {"competitions": [{"status": {"type": {"state": "in"}, "displayClock": "10'"}, "competitors": [{"homeAway": "home", "score": "0"}, {"homeAway": "away", "score": "0"}]}]},
                "keyEvents": [],
            },
            None,
        )
        _, st_fm = diff_match_events(
            m_fm,
            {
                "header": {"status": {"started": True, "finished": False, "liveTime": {"short": "10'"}}, "teams": [{"score": 0}, {"score": 0}]},
                "content": {"matchFacts": {"events": {"events": []}}},
            },
            None,
        )

        # Goal 1-0 scored by Kylian Mbappé across all 3 providers with spelling differences
        m_ss.home_score, m_ss.away_score = "1", "0"
        evs_ss, _ = diff_match_events(
            m_ss,
            {
                "event": {"status": {"type": "inprogress", "description": "1st half"}, "homeScore": {"current": 1}, "awayScore": {"current": 0}},
                "incidents": [{"id": 10, "incidentType": "goal", "time": 24, "isHome": True, "homeScore": 1, "awayScore": 0, "player": {"id": 9, "name": "Kylian Mbappé"}}],
            },
            st_ss,
        )
        m_es.home_score, m_es.away_score = "1", "0"
        evs_es, _ = diff_match_events(
            m_es,
            {
                "header": {"competitions": [{"status": {"type": {"state": "in"}, "displayClock": "24'"}, "competitors": [{"homeAway": "home", "score": "1"}, {"homeAway": "away", "score": "0"}]}]},
                "keyEvents": [{"id": "k1", "type": {"text": "Goal"}, "scoringPlay": True, "clock": {"displayValue": "24'"}, "team": {"id": "1"}, "participants": [{"athlete": {"displayName": "Kylian Mbappe"}}]}],
            },
            st_es,
        )
        m_fm.home_score, m_fm.away_score = "1", "0"
        evs_fm, _ = diff_match_events(
            m_fm,
            {
                "header": {"status": {"started": True, "finished": False, "liveTime": {"short": "24'"}}, "teams": [{"score": 1}, {"score": 0}]},
                "content": {"matchFacts": {"events": {"events": [{"eventId": "fi1", "type": "Goal", "isHome": True, "time": 24, "homeScore": 1, "awayScore": 0, "player": {"name": "K. Mbappé"}}]}}},
            },
            st_fm,
        )

        goal_ss = next(e for e in evs_ss if e.toggle_key == "fb_goals")
        goal_es = next(e for e in evs_es if e.toggle_key == "fb_goals")
        goal_fm = next(e for e in evs_fm if e.toggle_key == "fb_goals")
        self.assertEqual(goal_ss.dedupe_key, goal_es.dedupe_key)
        self.assertEqual(goal_ss.dedupe_key, goal_fm.dedupe_key)
        self.assertTrue(self.storage.mark_event_seen(goal_ss.dedupe_key, m_ss.provider, m_ss.match_id, goal_ss.toggle_key))
        self.assertFalse(self.storage.mark_event_seen(goal_es.dedupe_key, m_es.provider, m_es.match_id, goal_es.toggle_key))
        self.assertFalse(self.storage.mark_event_seen(goal_fm.dedupe_key, m_fm.provider, m_fm.match_id, goal_fm.toggle_key))

    def test_provider_priority_selection_and_sofascore_recovery(self) -> None:
        import time
        from app.notifier import WindowsToastNotifier
        from app.scheduler import SmartScheduler

        s0 = self.storage.get_settings()
        self.assertEqual(s0["provider_mode"], "auto")
        self.assertEqual(s0["provider_priority"], ["fotmob", "espn", "sofascore"])

        # Reorder priority & validate sanitization
        s1 = self.storage.update_settings({"provider_priority": ["espn", "sofascore"], "provider_mode": "invalid"})
        self.assertEqual(s1["provider_mode"], "auto")
        self.assertEqual(s1["provider_priority"], ["espn", "sofascore", "fotmob"])

        # Test Sofascore -> FotMob fallback & recovery when Sofascore is #1
        self.storage.update_settings({"provider_mode": "auto", "provider_priority": ["sofascore", "fotmob", "espn"]})
        follows = [self.storage.add_follow("sofascore", "team", "40655", "East Bengal FC")]
        calls: list[str] = []

        sched = SmartScheduler(self.storage, WindowsToastNotifier(), SofascoreProvider())
        m_ss = MatchSummary("sofascore", "ss_eb", "football", "1900", "ISL", "40655", "East Bengal FC", "99", "Mohun Bagan", int(time.time()) + 7200, "notstarted", "Not started", "", "")
        m_fm = MatchSummary("fotmob", "fm_eb", "football", "9478", "ISL", "fm_1", "East Bengal FC", "fm_2", "Mohun Bagan", int(time.time()) + 7200, "notstarted", "notstarted", "", "")
        m_es = MatchSummary("espn", "es_eb", "football", "ind.1", "ISL", "es_1", "East Bengal FC", "es_2", "Mohun Bagan", int(time.time()) + 7200, "notstarted", "Not started", "", "")

        def ss_up(_eid, _sport, include_last=False):
            calls.append("sofascore")
            return [m_ss]
        sched.sofascore.fetch_team_upcoming = ss_up
        sched.sofascore.fetch_live_matches = lambda _s: []
        sched.sofascore.fetch_live_matches_fast = lambda _s, **_kw: (False, [])
        sched.fotmob.fetch_matches_for_follows = lambda _f, **_kw: (calls.append("fotmob") or [m_fm])
        sched.espn.fetch_matches_for_follows = lambda _f: (calls.append("espn") or [m_es])

        # 1) Sofascore available -> ONLY Sofascore runs
        sched._sync_schedule(follows)
        self.assertEqual(sched._active_mode, "sofascore")
        self.assertEqual(calls, ["sofascore"])

        # 2) Sofascore blocked -> falls back to #2 FotMob only (since East Bengal covered, ESPN not needed)
        calls.clear()
        sched.sofascore._backoff_until = time.time() + 600
        sched._sync_schedule(follows)
        self.assertEqual(sched._active_mode, "failover")
        self.assertEqual(calls, ["fotmob"])
        self.assertEqual(list(sched._tracked.values())[0].provider, "fotmob")

        # 3) Sofascore recovers -> _tick() automatically switches back to Sofascore
        calls.clear()
        sched.sofascore._backoff_until = 0.0
        sched._tick()
        self.assertEqual(sched._active_mode, "sofascore")
        self.assertIn("sofascore", calls)
        self.assertEqual(list(sched._tracked.values())[0].provider, "sofascore")

        sched.espn.fetch_matches_for_follows = lambda _f: (calls.append("espn") or [m_es])
        # 4) Locked mode ("espn") uses ONLY ESPN
        calls.clear()
        self.storage.update_settings({"provider_mode": "espn"})
        sched._sync_schedule(follows)
        self.assertEqual(sched._active_mode, "espn")
        self.assertEqual(calls, ["espn"])

    def test_fotmob_newscore_penalty_minute_and_no_stale_70min_goal(self) -> None:
        """Regression test for Dortmund 1-1 Inter: FotMob homeScore/awayScore is pre-goal, newScore is [1,1]."""
        m = MatchSummary("fotmob", "6106270", "football", "42", "Champions League", "9789", "Borussia Dortmund", "8636", "Inter", 1700000000, "inprogress", "45'", "0", "1")
        st0 = {
            "status_type": "inprogress",
            "status_desc": "45'",
            "home_score": "0",
            "away_score": "1",
            "seen_inc": ["14853144"],
            "lineups_done": True,
            "scorers": ["Federico Dimarco 44'"],
            "pending_goals": {},
        }
        evs, st1 = diff_match_events(
            m,
            {
                "header": {"status": {"started": True, "finished": False, "liveTime": {"short": "70'"}}, "teams": [{"score": 1}, {"score": 1}]},
                "content": {
                    "matchFacts": {
                        "events": {
                            "events": [
                                {
                                    "eventId": 14853432,
                                    "type": "Goal",
                                    "time": 63,
                                    "isHome": True,
                                    "homeScore": 0,
                                    "awayScore": 1,
                                    "newScore": [1, 1],
                                    "goalDescription": "Penalty",
                                    "player": {"name": "Serhou Guirassy"},
                                },
                                {
                                    "eventId": 14853144,
                                    "type": "Goal",
                                    "time": 44,
                                    "isHome": False,
                                    "homeScore": 0,
                                    "awayScore": 0,
                                    "newScore": [0, 1],
                                    "player": {"name": "Federico Dimarco"},
                                    "assistInput": "Lautaro Martínez",
                                },
                            ]
                        }
                    }
                },
            },
            st0,
        )
        goals = [e for e in evs if e.toggle_key == "fb_goals"]
        self.assertEqual(len(goals), 1)
        self.assertIn("63' PENALTY GOAL !! Borussia Dortmund", goals[0].title)
        self.assertIn("Serhou Guirassy", goals[0].body)
        self.assertIn("Borussia Dortmund [1]-1 Inter", goals[0].body)
        self.assertEqual(st1["pending_goals"], {})

        # Verify backwards stale CDN cache frame (68’ 2-1 after 70’ 1-1) is ignored cleanly
        evs_stale, st2 = diff_match_events(
            m,
            {
                "header": {"status": {"started": True, "finished": False, "liveTime": {"short": "68\u2019"}}, "teams": [{"score": 2}, {"score": 1}]},
                "content": {"matchFacts": {"events": {"events": []}}},
            },
            st1,
        )
        self.assertEqual(evs_stale, [])
        self.assertEqual(st2["status_desc"], "70'")
        self.assertEqual(st2["home_score"], "1")

    def test_cricbuzz_cricket_follow_diff_and_logo(self) -> None:
        from app.providers.cricbuzz import CricbuzzProvider

        cb = CricbuzzProvider(storage=self.storage)
        cb._catalog = [
            {"entity_type": "team", "entity_id": "2", "name": "India", "sname": "IND", "slug": "india", "subtitle": "Test Teams • IND", "url": "https://www.cricbuzz.com/cricket-team/india/2", "image_id": "776162"},
            {"entity_type": "team", "entity_id": "97", "name": "India Women", "sname": "INDW", "slug": "india-women", "subtitle": "Women Teams • INDW", "url": "https://www.cricbuzz.com/cricket-team/india-women/97", "image_id": "776163"},
            {"entity_type": "team", "entity_id": "232", "name": "Bengal", "sname": "BEN", "slug": "bengal", "subtitle": "Domestic Teams • BEN", "url": "https://www.cricbuzz.com/cricket-team/bengal/232", "image_id": ""},
        ]
        cb._catalog_ts = 9999999999.0

        # Search returns exact team page URLs (not generic live-scores)
        res = cb.search("India", "cricket")
        urls = {r.name: r.url for r in res}
        self.assertEqual(urls.get("India"), "https://www.cricbuzz.com/cricket-team/india/2")
        self.assertEqual(urls.get("India Women"), "https://www.cricbuzz.com/cricket-team/india-women/97")

        # Strict ID matching: India (2) does NOT mix with India Women (97)
        m_indw = MatchSummary("cricbuzz", "169743", "cricket", "cb_11784", "India Women tour", "cb_260", "South Africa Women", "cb_97", "India Women", 1700000000, "inprogress", "In Progress", "", "", raw={"home_tid": "260", "away_tid": "97", "series_id": "11784"})
        f_ind_men = {"provider": "cricbuzz", "sport": "cricket", "entity_type": "team", "entity_id": "2", "name": "India", "slug": "india"}
        f_ind_wom = {"provider": "cricbuzz", "sport": "cricket", "entity_type": "team", "entity_id": "97", "name": "India Women", "slug": "india-women"}
        self.assertFalse(cb.matches_follow(m_indw, f_ind_men))
        self.assertTrue(cb.matches_follow(m_indw, f_ind_wom))

        m_beng = MatchSummary("cricbuzz", "901", "cricket", "cb_10", "Ranji Trophy", "cb_1", "Bengal", "cb_2", "Mumbai", 1700000000, "notstarted", "Preview", "", "", raw={"home_tid": "232", "away_tid": "240", "series_id": "10"})
        m_rcb = MatchSummary("cricbuzz", "902", "cricket", "cb_20", "IPL", "cb_3", "Royal Challengers Bengaluru", "cb_4", "Mumbai Indians", 1700000000, "notstarted", "Preview", "", "", raw={"home_tid": "59", "away_tid": "62", "series_id": "20"})
        f_beng = {"provider": "sofascore", "sport": "cricket", "entity_type": "team", "entity_id": "298705", "name": "Bengal"}
        self.assertTrue(cb.matches_follow(m_beng, f_beng))
        self.assertFalse(cb.matches_follow(m_rcb, f_beng))

        # Pre-match -> toss -> live -> wicket + 50 milestone + 6
        _, st0 = diff_match_events(
            m_beng,
            {"state": "Preview", "status": "Preview", "stype": "notstarted", "innings": [], "bat_team": {}, "toss": {}},
            None,
        )
        m_beng.status_type = "inprogress"
        evs1, st1 = diff_match_events(
            m_beng,
            {
                "state": "In Progress",
                "status": "Bengal opt to bat",
                "stype": "inprogress",
                "match_format": "T20",
                "toss": {"tossWinnerName": "Bengal", "decision": "Batting"},
                "innings": [{"inningsId": 1, "batTeamName": "Bengal", "score": 142, "wickets": 4, "overs": "16.3"}],
                "bat_team": {"teamName": "Bengal", "teamScore": 142, "teamWkts": 4},
                "striker": {"id": 51, "name": "A Majumdar", "runs": 54, "balls": 34, "fours": 5, "sixes": 2, "strikeRate": "158.8"},
                "bowler": {"name": "S Thakur", "overs": 3, "runs": 28, "wickets": 2},
                "last_wicket": "M Tiwary b S Thakur 18(14)",
                "overs": "16.3",
            },
            st0,
        )
        toggles = {e.toggle_key for e in evs1}
        self.assertIn("cr_toss_xi", toggles)
        self.assertIn("cr_start", toggles)
        self.assertIn("cr_wickets", toggles)
        self.assertIn("cr_milestones", toggles)
        self.assertIn("cr_boundaries", toggles)
        wkt_ev = next(e for e in evs1 if e.toggle_key == "cr_wickets")
        self.assertIn("Bengal 142/4 (16.3 ov)", wkt_ev.title)
        self.assertIn("M Tiwary b S Thakur", wkt_ev.body)

        # Innings Break -> target 143 + Result
        evs2, st2 = diff_match_events(
            m_beng,
            {
                "state": "Innings Break",
                "status": "Mumbai need 143 runs",
                "stype": "inprogress",
                "match_format": "T20",
                "innings": [
                    {"inningsId": 1, "batTeamName": "Bengal", "score": 142, "wickets": 8, "overs": "20.0"},
                    {"inningsId": 2, "batTeamName": "Mumbai", "score": 0, "wickets": 0, "overs": "0.0"},
                ],
                "bat_team": {"teamName": "Mumbai", "teamScore": 0, "teamWkts": 0},
                "overs": "0.0",
            },
            st1,
        )
        brk = next(e for e in evs2 if e.toggle_key == "cr_innings_break")
        self.assertIn("Target: 143", brk.title)

        evs3, _ = diff_match_events(
            m_beng,
            {
                "state": "Complete",
                "status": "Bengal won by 15 runs",
                "stype": "finished",
                "match_format": "T20",
                "innings": [
                    {"inningsId": 1, "batTeamName": "Bengal", "score": 142, "wickets": 8, "overs": "20.0"},
                    {"inningsId": 2, "batTeamName": "Mumbai", "score": 127, "wickets": 9, "overs": "20.0"},
                ],
                "bat_team": {},
            },
            st2,
        )
        res_ev = next(e for e in evs3 if e.toggle_key == "cr_result")
        self.assertIn("Bengal won by 15 runs", res_ev.body)

    def test_cricbuzz_wtc_search_url_and_matching(self) -> None:
        from app.providers.cricbuzz import (
            CricbuzzProvider,
            WTC_ENTITY_ID,
            WTC_SERIES_URL,
            _map_cb_state,
            _parse_wiki_wtc_windows,
        )

        cb = CricbuzzProvider(storage=self.storage)
        cb._catalog = []
        cb._catalog_ts = 9999999999.0
        cb._wtc_ts = 9999999999.0

        # Sample Wikipedia WTC schedule blocks: Ashes (Nov 2025) & Trans-Tasman (Dec 2026)
        sample_wiki = """
        {{Cricket match summary
        | date = 21–25 November 2025
        | team1 = {{cr-rt|AUS}}
        | team2 = {{cr|ENG}}
        }}
        {{Cricket match summary
        | date = 9–13 December 2026
        | team1 = {{cr-rt|AUS}}
        | team2 = {{cr|NZL}}
        }}
        """
        cb._wtc_windows = _parse_wiki_wtc_windows(sample_wiki)
        self.assertEqual(len(cb._wtc_windows), 2)

        # Search by "WTC" and "World Test Championship" returns cb_wtc with WTC points-table URL
        res_wtc = cb.search("WTC", "cricket")
        self.assertTrue(any(r.entity_id == WTC_ENTITY_ID and r.url == WTC_SERIES_URL for r in res_wtc))
        res_full = cb.search("World Test Championship", "cricket")
        self.assertTrue(any(r.entity_id == WTC_ENTITY_ID and r.url == WTC_SERIES_URL for r in res_full))

        # Pasting official Cricbuzz WTC URL returns cb_wtc league entity
        parsed = cb.parse_url(WTC_SERIES_URL)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.entity_type, "league")
        self.assertEqual(parsed.entity_id, WTC_ENTITY_ID)
        self.assertEqual(parsed.url, WTC_SERIES_URL)

        # Matches official WTC Test inside window; rejects non-WTC Tests (e.g. 150th Anniversary One-off Test in Mar 2027), ODI, and warm-ups
        f_wtc = {"provider": "cricbuzz", "sport": "cricket", "entity_type": "league", "entity_id": WTC_ENTITY_ID, "name": "ICC World Test Championship", "slug": "icc-world-test-championship"}
        dec10_ts = 1796860800  # 2026-12-10 UTC (within Dec 9-13 WTC window)
        mar2027_ts = 1804734000  # 2027-03-11 UTC (outside 2025-26 Ashes WTC window)
        m_wtc_test = MatchSummary(
            "cricbuzz", "151217", "cricket", "cb_11858", "New Zealand tour of Australia, 2026-27",
            "cb_4", "Australia", "cb_13", "New Zealand", dec10_ts, "stumps", "Day 2: Stumps",
            "379", "148/2", "Stumps",
            raw={"home_tid": "4", "away_tid": "13", "series_id": "11858", "match_format": "TEST"},
        )
        m_non_wtc_test = MatchSummary(
            "cricbuzz", "151378", "cricket", "cb_11883", "Australia vs England, 150th Anniversary One-off Test Match, 2027",
            "cb_4", "Australia", "cb_9", "England", mar2027_ts, "notstarted", "Preview",
            raw={"home_tid": "4", "away_tid": "9", "series_id": "11883", "match_format": "TEST"},
        )
        m_odi = MatchSummary(
            "cricbuzz", "151299", "cricket", "cb_11858", "New Zealand tour of Australia, 2026-27",
            "cb_4", "Australia", "cb_13", "New Zealand", dec10_ts, "notstarted", "Preview",
            raw={"home_tid": "4", "away_tid": "13", "series_id": "11858", "match_format": "ODI"},
        )
        m_warmup = MatchSummary(
            "cricbuzz", "151300", "cricket", "cb_11612", "SA v ENG 2026-27",
            "cb_999", "CSA Invitation XI", "cb_9", "England", dec10_ts, "stumps", "Day 1: Stumps",
            raw={"home_tid": "999", "away_tid": "9", "series_id": "11612", "match_format": "TEST", "match_desc": "2 Days Warm-Up Match"},
        )
        self.assertTrue(cb.matches_follow(m_wtc_test, f_wtc))
        self.assertFalse(cb.matches_follow(m_non_wtc_test, f_wtc))
        self.assertFalse(cb.matches_follow(m_odi, f_wtc))
        self.assertFalse(cb.matches_follow(m_warmup, f_wtc))

        # Stumps classification & Scheduler separation between LIVE NOW and STUMPS / ENDED TODAY
        import time
        from app.notifier import WindowsToastNotifier
        from app.scheduler import SmartScheduler

        self.assertEqual(_map_cb_state("Stumps", "Day 2: Stumps - New Zealand trail by 231 runs"), "stumps")
        sched = SmartScheduler(self.storage, WindowsToastNotifier(), SofascoreProvider())
        now_ts = int(time.time())
        m_live = MatchSummary("fotmob", "f1", "football", "47", "ISL", "fm_1", "Kerala Blasters", "fm_2", "SC Delhi", now_ts, "inprogress", "8'", "0", "0", "8'")
        m_fin = MatchSummary("fotmob", "f2", "football", "42", "UCL", "fm_3", "Arsenal", "fm_4", "Real Madrid", now_ts - 7200, "finished", "FT", "2", "4", "FT")
        with sched._state_lock:
            sched._tracked = {"live1": m_live, "stumps1": m_wtc_test, "fin1": m_fin}
        sched._save_cached_schedule()

        # Reloading cached schedule preserves >12h old Stumps multi-day Tests cleanly
        sched_reloaded = SmartScheduler(self.storage, WindowsToastNotifier(), SofascoreProvider())
        snap = sched_reloaded.get_status_snapshot()
        self.assertEqual([m["match_id"] for m in snap["live_matches"]], ["f1"])
        self.assertEqual([m["match_id"] for m in snap["ended_matches"]], ["151217", "f2"])

        # Cricket session break alerts: Lunch -> Tea -> Stumps (and no false Tea on "Team")
        _, cst0 = diff_match_events(
            m_wtc_test,
            {"state": "In Progress", "status": "Day 2: 1st Session", "stype": "inprogress", "innings": [{"inningsId": 1, "batTeamName": "Australia", "score": 379, "wickets": 10}], "bat_team": {}},
            None,
        )
        cevs_lunch, cst1 = diff_match_events(
            m_wtc_test,
            {"state": "Lunch", "status": "Day 2: Lunch - Australia lead by 300 runs", "stype": "inprogress", "innings": [{"inningsId": 1, "batTeamName": "Australia", "score": 379, "wickets": 10}, {"inningsId": 2, "batTeamName": "New Zealand", "score": 79, "wickets": 1}], "bat_team": {}},
            cst0,
        )
        self.assertTrue(any(e.toggle_key == "cr_session_breaks" and e.title.startswith("Lunch:") for e in cevs_lunch))

        cevs_tea, cst2 = diff_match_events(
            m_wtc_test,
            {"state": "Tea", "status": "Day 2: Tea - New Zealand trail by 250 runs", "stype": "inprogress", "innings": [{"inningsId": 1, "batTeamName": "Australia", "score": 379, "wickets": 10}, {"inningsId": 2, "batTeamName": "New Zealand", "score": 129, "wickets": 2}], "bat_team": {}},
            cst1,
        )
        self.assertTrue(any(e.toggle_key == "cr_session_breaks" and e.title.startswith("Tea:") for e in cevs_tea))

        cevs_stumps, cst3 = diff_match_events(
            m_wtc_test,
            {"state": "Stumps", "status": "Day 2: Stumps - New Zealand trail by 231 runs", "stype": "stumps", "innings": [{"inningsId": 1, "batTeamName": "Australia", "score": 379, "wickets": 10}, {"inningsId": 2, "batTeamName": "New Zealand", "score": 148, "wickets": 2}], "bat_team": {}},
            cst2,
        )
        self.assertTrue(any(e.toggle_key == "cr_session_breaks" and e.title.startswith("Stumps:") for e in cevs_stumps))

        # Repeat Stumps poll must NOT re-emit
        cevs_stumps_dup, _ = diff_match_events(
            m_wtc_test,
            {"state": "Stumps", "status": "Day 2: Stumps - New Zealand trail by 231 runs", "stype": "stumps", "innings": [{"inningsId": 1, "batTeamName": "Australia", "score": 379, "wickets": 10}, {"inningsId": 2, "batTeamName": "New Zealand", "score": 148, "wickets": 2}], "bat_team": {}},
            cst3,
        )
        self.assertFalse(any(e.toggle_key == "cr_session_breaks" for e in cevs_stumps_dup))

    def test_targeted_sofascore_routing_and_women_reserves_isolation(self) -> None:
        import time
        from app.notifier import WindowsToastNotifier
        from app.providers.espn import norm_team_key
        from app.providers.fotmob import FotMobProvider
        from app.scheduler import SmartScheduler

        # Women, Reserves & U23/U17 must stay distinct from senior men
        self.assertEqual(norm_team_key("East Bengal FC"), "eastbengal")
        self.assertEqual(norm_team_key("East Bengal Women"), "eastbengalwomen")
        self.assertEqual(norm_team_key("East Bengal FC Reserves"), "eastbengalreserves")
        self.assertNotEqual(norm_team_key("India"), norm_team_key("India U23"))

        # Poisoned senior men's cached FotMob mapping for Women's follow is auto-rejected
        self.storage.set_kv("fotmob_id_map", {"team:501460": ["165184", "east-bengal-fc"]})
        fm = FotMobProvider(storage=self.storage)
        fm._backoff_until = time.time() + 60
        self.assertIsNone(fm._resolve_id("team", "501460", "East Bengal FC", subtitle="Women • Indian Women's League"))

        # Targeted routing: Men's East Bengal -> FotMob; Women/Reserves/F1 -> Sofascore only
        self.storage.update_settings({"provider_mode": "auto", "provider_priority": ["fotmob", "espn", "sofascore"]})
        f_men = self.storage.add_follow("sofascore", "team", "40655", "East Bengal FC", "football", subtitle="Men • ISL", source_provider="auto")
        f_wom = self.storage.add_follow("sofascore", "team", "501460", "East Bengal FC", "football", subtitle="Women • IWL", source_provider="sofascore")
        f_res = self.storage.add_follow("sofascore", "team", "492818", "East Bengal FC Reserves", "football", subtitle="Men • Calcutta Premier Division", source_provider="sofascore")
        f_f1 = self.storage.add_follow("sofascore", "team", "214908", "Ferrari", "motorsport", subtitle="Motorsport Team")
        self.assertEqual(f_f1["source_provider"], "sofascore")

        sched = SmartScheduler(self.storage, WindowsToastNotifier(), SofascoreProvider())
        now_ts = int(time.time()) + 3600
        fm_called_ids: list[str] = []
        ss_called_ids: list[str] = []

        def fake_fm_fetch(follows, max_entities=25):
            fm_called_ids.extend(str(f["entity_id"]) for f in follows)
            return [MatchSummary("fotmob", "m_isl", "football", "9478", "ISL", "fm_165184", "East Bengal FC", "fm_2", "Kerala Blasters", now_ts, "notstarted", "Preview")]

        def fake_ss_team(tid, sport_hint="football", include_last=False):
            ss_called_ids.append(f"{sport_hint}:{tid}")
            if tid == "501460":
                return [MatchSummary("sofascore", "s_wom", "football", "21726", "Indian Women's League", "501460", "East Bengal FC", "999", "Gokulam Kerala", now_ts + 60, "notstarted", "Not started")]
            if tid == "214908":
                return [MatchSummary("sofascore", "s_f1", "motorsport", "40", "Formula 1", "214908", "Ferrari", "", "", now_ts + 120, "notstarted", "Not started")]
            return []

        sched.fotmob.fetch_matches_for_follows = fake_fm_fetch
        sched.espn.fetch_matches_for_follows = lambda _f: []
        sched.sofascore.fetch_team_upcoming = fake_ss_team

        sched._sync_schedule([f_men, f_wom, f_res, f_f1])

        # Only senior Men's went to FotMob; ONLY Women, Reserves & F1 went to Sofascore!
        self.assertEqual(fm_called_ids, ["40655"])
        self.assertEqual(set(ss_called_ids), {"football:501460", "football:492818", "motorsport:214908"})

        # Women/Reserves must NOT cross-match Men's ISL match
        men_match = next(m for m in sched._tracked.values() if m.match_id == "m_isl")
        matched_ids = {f["entity_id"] for f in sched._match_follows(men_match, [f_men, f_wom, f_res])}
        self.assertEqual(matched_ids, {"40655"})


if __name__ == "__main__":
    unittest.main()
