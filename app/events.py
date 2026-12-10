"""Pure event-diffing engine for Football, Cricket, and F1/Other sports."""

from __future__ import annotations

import hashlib
import re
from typing import Any
import unicodedata

from app.providers.base import MatchEvent, MatchSummary
from app.providers.espn import norm_team_key, transliterate_latin


def _short_group(x_sig: str) -> str:
    return "m_" + hashlib.md5(x_sig.encode("utf-8")).hexdigest()[:12]


def _ascii_token(name: str) -> str:
    s = transliterate_latin(name)
    return re.sub(r"[^a-z0-9]", "", s)[:12]


def _clean_team_token(name: str) -> str:
    return norm_team_key(name)[:12]


def cross_provider_match_sig(match: MatchSummary) -> str:
    """Normalized signature to prevent duplicate alerts across Sofascore, ESPN, and FotMob."""
    hour_bucket = match.start_ts // 3600 if match.start_ts else 0
    t1 = _clean_team_token(match.home_name)
    t2 = _clean_team_token(match.away_name)
    pair = "_".join(sorted((t1, t2)))
    return f"{match.sport}:{hour_bucket}:{pair}"


def _is_stale_minute_regression(prev_desc: str, sdesc: str) -> bool:
    """Return True when live football clock jumps backwards (e.g. stale CDN edge 80' -> 72')."""
    def _parse(txt: str) -> tuple[int, int] | None:
        m = re.match(r"^(\d+)(?:\+(\d+))?\s*['\u2019]$", (txt or "").strip())
        return (int(m.group(1)), int(m.group(2) or 0)) if m else None
    mt_old = _parse(prev_desc)
    mt_new = _parse(sdesc)
    return mt_old is not None and mt_new is not None and mt_new < mt_old


def _format_minute(time_val: Any, added_val: Any = None) -> str:
    if time_val is None or time_val == "":
        return ""
    try:
        t = int(time_val)
    except (TypeError, ValueError):
        return str(time_val)
    if added_val and str(added_val).isdigit() and int(added_val) > 0 and int(added_val) < 900:
        return f"{t}+{int(added_val)}'"
    return f"{t}'"


def _format_bracket_score(
    home_name: str,
    hs: Any,
    aws: Any,
    away_name: str,
    is_home: bool | None,
) -> str:
    h_txt = f"[{hs}]" if is_home is True else f"{hs}"
    a_txt = f"[{aws}]" if is_home is False else f"{aws}"
    return f"{home_name} {h_txt}-{a_txt} {away_name}"


def diff_match_events(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    """Compare current match details against prev_state and return (new_events, next_state).

    When `prev_state` is None and the match is already `inprogress`, historical in-match
    incidents are seeded silently into `next_state` so the user is not spammed on startup.
    """
    if match.sport == "cricket":
        if match.provider == "cricbuzz":
            return _diff_cricbuzz_cricket(match, details, prev_state)
        return _diff_cricket(match, details, prev_state)
    if match.sport == "football":
        if match.provider == "espn":
            return _diff_espn_football(match, details, prev_state)
        if match.provider == "fotmob":
            return _diff_fotmob_football(match, details, prev_state)
        return _diff_sofascore_football(match, details, prev_state)
    return _diff_other_sport(match, details, prev_state)


# ==============================================================================
# FOOTBALL: SOFASCORE
# ==============================================================================
def _diff_sofascore_football(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    events: list[MatchEvent] = []
    ev_obj = details.get("event") or match.raw or {}
    status = ev_obj.get("status") or {}
    stype = str(status.get("type") or match.status_type).lower()
    sdesc = str(status.get("description") or match.status_desc)
    scode = int(status.get("code") or 0)

    hs = str((ev_obj.get("homeScore") or {}).get("current") if (ev_obj.get("homeScore") or {}).get("current") is not None else (match.home_score or "0"))
    aws = str((ev_obj.get("awayScore") or {}).get("current") if (ev_obj.get("awayScore") or {}).get("current") is not None else (match.away_score or "0"))
    agg_h = (ev_obj.get("homeScore") or {}).get("aggregated")
    agg_a = (ev_obj.get("awayScore") or {}).get("aggregated")
    agg_suffix = f" • Agg: {agg_h}-{agg_a}" if agg_h is not None and agg_a is not None else ""
    scoreline = f"{match.home_name} {hs} - {aws} {match.away_name}"
    x_sig = cross_provider_match_sig(match)
    attr = f"{match.league_name} • Sofascore" if match.league_name else "Sofascore"

    seeded_only = prev_state is None and stype in ("inprogress", "interrupted", "stumps")
    prev = prev_state or {}
    prev_type = prev.get("status_type", "notstarted")
    prev_desc = prev.get("status_desc", "")
    seen_inc: set[str] = set(prev.get("seen_inc", []))
    lineups_done = bool(prev.get("lineups_done", False))
    scorers_list: list[str] = list(prev.get("scorers", []))
    prev_hs = str(prev.get("home_score", "0"))
    prev_aws = str(prev.get("away_score", "0"))
    pending_goals: dict[str, str] = dict(prev.get("pending_goals", {}))
    group_id = _short_group(x_sig)

    # 1. Lineups announced
    lineups = details.get("lineups") or {}
    if not lineups_done and lineups.get("confirmed"):
        lineups_done = True
        if not seeded_only and stype in ("notstarted", "inprogress"):
            h_form = (lineups.get("home") or {}).get("formation") or ""
            a_form = (lineups.get("away") or {}).get("formation") or ""
            form_txt = f"Formations: {h_form} vs {a_form}" if (h_form and a_form) else "Starting XIs confirmed"
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_lineups",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_lineups",
                    title=f"Lineups Announced: {match.home_name} vs {match.away_name}",
                    body=form_txt,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    # 2. Status transitions (Kick-off, 2nd half, HT, ET, Penalties, FT)
    if not seeded_only and (stype != prev_type or sdesc != prev_desc):
        desc_l = sdesc.lower()
        if prev_type == "notstarted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_kickoff_1h",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_kickoff",
                    title=f"Kick-Off! {match.home_name} vs {match.away_name}",
                    body=f"1st Half underway\n{match.league_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif "halftime" in desc_l or desc_l == "ht" or scode == 31:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_ht",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_half_time",
                    title=f"Half-Time: {scoreline}",
                    body=f"1st Half complete{agg_suffix}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif ("2nd half" in desc_l or scode == 7) and ("halftime" in prev_desc.lower() or prev_desc.lower() == "ht"):
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_kickoff_2h",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_kickoff",
                    title=f"2nd Half Underway: {scoreline}",
                    body=f"{match.home_name} vs {match.away_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif any(k in desc_l for k in ("1st extra", "2nd extra", "extra time", "penalties")) and sdesc != prev_desc:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_et_{desc_l}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_extra_time_penalties",
                    title=f"{sdesc}: {scoreline}",
                    body=f"{match.home_name} vs {match.away_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif stype == "finished" and prev_type != "finished":
            pen_h = (ev_obj.get("homeScore") or {}).get("penalties")
            pen_a = (ev_obj.get("awayScore") or {}).get("penalties")
            pen_line = f" (Pens: {pen_h}-{pen_a})" if pen_h is not None and pen_a is not None else ""
            summary = ", ".join(scorers_list[-4:]) if scorers_list else "Match concluded"
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_ft",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_full_time",
                    title=f"Full-Time: {scoreline}{pen_line}",
                    body=f"{summary}{agg_suffix}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    # 3. Incidents (Goals, VAR, Cards, Missed Pens, Shootout)
    incidents = details.get("incidents") or []
    scored_pairs_with_names: set[str] = set()
    for inc in reversed(incidents):  # Chronological order
        raw_id = inc.get("id")
        itype = str(inc.get("incidentType") or "").lower()
        iclass = str(inc.get("incidentClass") or "").lower()
        minute = _format_minute(inc.get("time"), inc.get("addedTime"))
        player_name = str((inc.get("player") or {}).get("name") or (inc.get("playerName") or "")).strip()
        assist_name = str((inc.get("assist1") or {}).get("name") or "").strip()
        is_home = inc.get("isHome")
        team_name = match.home_name if is_home is True else (match.away_name if is_home is False else "")
        inc_hs = inc.get("homeScore")
        inc_aws = inc.get("awayScore")
        score_pair = f"{inc_hs}_{inc_aws}" if inc_hs is not None and inc_aws is not None else f"{hs}_{aws}"
        inc_score = f"{match.home_name} {inc_hs} - {inc_aws} {match.away_name}" if inc_hs is not None and inc_aws is not None else scoreline
        iid = str(raw_id or f"{itype}_{inc.get('time')}_{inc.get('addedTime')}_{score_pair}")

        if itype == "goal" and player_name:
            scored_pairs_with_names.add(score_pair)
            label = f"{player_name} {minute}".strip()
            if label and label not in scorers_list:
                scorers_list.append(label)

        if iid in seen_inc:
            continue

        # Wait to mark a goal incident as seen until scorer name is present
        if itype == "goal" and not player_name:
            if not seeded_only:
                pending_goals.setdefault(score_pair, team_name)
            continue

        seen_inc.add(iid)
        if seeded_only:
            continue

        if itype == "goal":
            tag = "PENALTY GOAL !!" if iclass == "penalty" else ("OWN GOAL !!" if iclass == "owngoal" else "GOAL !!")
            assist_txt = f" (Assist: {assist_name})" if assist_name else ""
            scorer_line = f"Own Goal by {player_name}" if iclass == "owngoal" else f"{player_name}{assist_txt}"
            b_hs = inc_hs if inc_hs is not None else hs
            b_aws = inc_aws if inc_aws is not None else aws
            bracket_score = _format_bracket_score(match.home_name, b_hs, b_aws, match.away_name, is_home)
            was_pending = score_pair in pending_goals
            pending_goals.pop(score_pair, None)
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:goal_scorer:{score_pair}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_goals",
                    title=f"{minute} {tag} {team_name}".strip(),
                    body=f"⚽ {scorer_line}\n{bracket_score}{agg_suffix}",
                    attribution=attr,
                    launch_url=match.url,
                    is_urgent=not was_pending,
                    toast_tag=f"g_{score_pair}",
                    toast_group=group_id,
                    silent_update=was_pending,
                )
            )
        elif itype == "vardecision":
            confirmed = inc.get("confirmed")
            reason_txt = str(inc.get("reason") or "VAR Check")
            verdict = "Goal Confirmed" if confirmed else "Goal Disallowed / Overturned"
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:var:{minute}:{_ascii_token(player_name or team_name)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_var_disallowed",
                    title=f"VAR Update ({minute}): {verdict}",
                    body=f"{player_name or team_name} — {reason_txt}\n{scoreline}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif itype == "ingamepenalty":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:misspen:{minute}:{_ascii_token(player_name)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_missed_penalties",
                    title=f"Missed Penalty! {team_name} ({minute})",
                    body=f"{player_name or 'Penalty'} missed/saved\n{scoreline}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif itype == "card":
            p_tok = _ascii_token(player_name)
            if iclass == "yellow":
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:yc:{minute}:{p_tok}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_yellow_cards",
                        title=f"Yellow Card: {player_name} ({minute})",
                        body=f"{team_name} • {scoreline}",
                        attribution=attr,
                        launch_url=match.url,
                    )
                )
            elif iclass in ("red", "yellowred"):
                kind = "2nd Yellow -> Red Card" if iclass == "yellowred" else "Straight Red Card"
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:rc:{minute}:{p_tok}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_red_cards",
                        title=f"RED CARD! {player_name} ({minute})",
                        body=f"{team_name} ({kind})\n{scoreline}",
                        attribution=attr,
                        launch_url=match.url,
                        is_urgent=True,
                    )
                )
        elif itype == "penaltyshootout":
            scored = iclass == "scored"
            res_txt = "Scored" if scored else "Missed/Saved"
            ph = inc_hs if inc_hs is not None else ((ev_obj.get("homeScore") or {}).get("penalties") or 0)
            pa = inc_aws if inc_aws is not None else ((ev_obj.get("awayScore") or {}).get("penalties") or 0)
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:ps:{iid}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_extra_time_penalties",
                    title=f"Shootout: {player_name} ({res_txt})",
                    body=f"{team_name} • Pens: {ph}-{pa}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    # Instant Goal Alert if scoreline rose before scorer incident arrived
    for sp in scored_pairs_with_names:
        pending_goals.pop(sp, None)

    if not seeded_only and stype == "inprogress":
        try:
            cur_pair = f"{hs}_{aws}"
            home_up = int(hs) > int(prev_hs)
            away_up = int(aws) > int(prev_aws)
            if (home_up or away_up) and cur_pair not in scored_pairs_with_names and cur_pair not in pending_goals:
                is_home_scorer = True if home_up else False
                scoring_team = match.home_name if home_up else match.away_name
                min_txt = match.minute_display or sdesc or ""
                bracket_score = _format_bracket_score(match.home_name, hs, aws, match.away_name, is_home_scorer)
                pending_goals[cur_pair] = scoring_team
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:goal_instant:{cur_pair}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_goals",
                        title=f"{min_txt} GOAL !! {scoring_team}".strip(),
                        body=f"{bracket_score}{agg_suffix}",
                        attribution=attr,
                        launch_url=match.url,
                        is_urgent=True,
                        toast_tag=f"g_{cur_pair}",
                        toast_group=group_id,
                        silent_update=False,
                    )
                )
        except ValueError:
            pass

    next_state = {
        "status_type": stype,
        "status_desc": sdesc,
        "home_score": hs,
        "away_score": aws,
        "seen_inc": list(seen_inc)[-80:],
        "lineups_done": lineups_done,
        "scorers": scorers_list[-12:],
        "pending_goals": pending_goals,
    }
    return events, next_state


# ==============================================================================
# FOOTBALL: ESPN PUBLIC FALLBACK
# ==============================================================================
def _diff_espn_football(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    events: list[MatchEvent] = []
    header = details.get("header") or {}
    hcomp = (header.get("competitions") or [{}])[0]
    competitors = hcomp.get("competitors") or []

    hs = match.home_score or "0"
    aws = match.away_score or "0"
    if len(competitors) >= 2:
        h_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        a_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
        if h_c.get("score") is not None:
            hs = str(h_c.get("score"))
        if a_c.get("score") is not None:
            aws = str(a_c.get("score"))

    st_obj = hcomp.get("status") or {}
    st_type_obj = st_obj.get("type") or {}
    state = str(st_type_obj.get("state") or "").lower()
    st_name = str(st_type_obj.get("name") or "")
    clock = str(st_obj.get("displayClock") or "")

    if state == "in":
        stype = "inprogress"
        sdesc = "HT" if "HALFTIME" in st_name else (clock or match.status_desc or "LIVE")
    elif state == "post":
        stype = "finished"
        sdesc = str(st_type_obj.get("shortDetail") or "FT")
    elif state == "pre":
        stype = "notstarted"
        sdesc = "Not started"
    else:
        stype = match.status_type
        sdesc = match.status_desc

    scoreline = f"{match.home_name} {hs} - {aws} {match.away_name}"
    x_sig = cross_provider_match_sig(match)
    attr = f"{match.league_name} • ESPN" if match.league_name else "ESPN"

    seeded_only = prev_state is None and stype in ("inprogress", "interrupted", "stumps")
    prev = prev_state or {}
    prev_type = prev.get("status_type", "notstarted")
    prev_desc = prev.get("status_desc", "")
    seen_inc: set[str] = set(prev.get("seen_inc", []))
    lineups_done = bool(prev.get("lineups_done", False))
    scorers_list: list[str] = list(prev.get("scorers", []))
    prev_hs = str(prev.get("home_score", "0"))
    prev_aws = str(prev.get("away_score", "0"))
    pending_goals: dict[str, str] = dict(prev.get("pending_goals", {}))
    group_id = _short_group(x_sig)

    rosters = details.get("rosters") or []
    if not lineups_done and len(rosters) >= 2 and any(r.get("roster") for r in rosters):
        lineups_done = True
        if not seeded_only and stype in ("notstarted", "inprogress"):
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_lineups",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_lineups",
                    title=f"Lineups Announced: {match.home_name} vs {match.away_name}",
                    body="Starting XIs confirmed",
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    if not seeded_only and (stype != prev_type or sdesc != prev_desc):
        if prev_type == "notstarted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_kickoff_1h",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_kickoff",
                    title=f"Kick-Off! {match.home_name} vs {match.away_name}",
                    body=f"1st Half underway\n{match.league_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif sdesc == "HT" and prev_desc != "HT":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_ht",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_half_time",
                    title=f"Half-Time: {scoreline}",
                    body="1st Half complete",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif prev_desc == "HT" and stype == "inprogress" and sdesc != "HT":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_kickoff_2h",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_kickoff",
                    title=f"2nd Half Underway: {scoreline}",
                    body=f"{match.home_name} vs {match.away_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif stype == "finished" and prev_type != "finished":
            summary = ", ".join(scorers_list[-4:]) if scorers_list else "Match concluded"
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_ft",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_full_time",
                    title=f"Full-Time: {scoreline}",
                    body=summary,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    key_events = details.get("keyEvents") or []
    raw_details = hcomp.get("details") or details.get("details") or []
    scored_pairs_with_names: set[str] = set()

    run_hs, run_aws = 0, 0
    for ke in key_events:
        etype = str((ke.get("type") or {}).get("text") or "").lower()
        minute = str((ke.get("clock") or {}).get("displayValue") or "").strip()
        is_scoring = bool(ke.get("scoringPlay"))
        text_desc = str(ke.get("text") or "")
        parts = ke.get("participants") or []
        scorer = str((parts[0].get("athlete") or {}).get("displayName") or "") if parts else ""
        assist = str((parts[1].get("athlete") or {}).get("displayName") or "") if len(parts) > 1 else ""
        team_obj = ke.get("team") or {}
        tid = f"espn_{team_obj.get('id') or ''}"
        is_home: bool | None = True if tid == match.home_id else (False if tid == match.away_id else None)
        if is_home is None and text_desc:
            if f"({match.home_name})" in text_desc:
                is_home = True
            elif f"({match.away_name})" in text_desc:
                is_home = False

        if is_scoring:
            if is_home is True:
                run_hs += 1
            elif is_home is False:
                run_aws += 1

        score_pair = f"{run_hs}_{run_aws}" if (is_scoring and is_home is not None) else f"{hs}_{aws}"
        team_name = match.home_name if is_home is True else (match.away_name if is_home is False else "")
        iid = str(ke.get("id") or f"ke_{etype}_{minute}_{_ascii_token(scorer)}_{score_pair}")

        if is_scoring and scorer:
            scored_pairs_with_names.add(score_pair)
            lbl = f"{scorer} {minute}".strip()
            if lbl not in scorers_list:
                scorers_list.append(lbl)

        if iid in seen_inc:
            continue
        if is_scoring and not scorer:
            if not seeded_only:
                pending_goals.setdefault(score_pair, team_name)
            continue

        seen_inc.add(iid)
        if seeded_only:
            continue

        if is_scoring:
            is_og = "own goal" in etype or "own goal" in text_desc.lower()
            is_pen = "penalty" in etype or "converts the penalty" in text_desc.lower()
            tag = "OWN GOAL !!" if is_og else ("PENALTY GOAL !!" if is_pen else "GOAL !!")
            assist_txt = f" (Assist: {assist})" if assist else ""
            scorer_line = f"Own Goal by {scorer}" if is_og else f"{scorer}{assist_txt}"
            b_hs, b_aws = (run_hs, run_aws) if is_home is not None else (hs, aws)
            bracket_score = _format_bracket_score(match.home_name, b_hs, b_aws, match.away_name, is_home)
            was_pending = score_pair in pending_goals
            pending_goals.pop(score_pair, None)
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:goal_scorer:{score_pair}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_goals",
                    title=f"{minute} {tag} {team_name}".strip(),
                    body=f"⚽ {scorer_line}\n{bracket_score}",
                    attribution=attr,
                    launch_url=match.url,
                    is_urgent=not was_pending,
                    toast_tag=f"g_{score_pair}",
                    toast_group=group_id,
                    silent_update=was_pending,
                )
            )
        elif "red card" in etype and scorer:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:rc:{minute}:{_ascii_token(scorer)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_red_cards",
                    title=f"RED CARD! {scorer} ({minute})",
                    body=f"{team_name}\n{scoreline}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif "yellow card" in etype and scorer:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:yc:{minute}:{_ascii_token(scorer)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_yellow_cards",
                    title=f"Yellow Card: {scorer} ({minute})",
                    body=f"{team_name} • {scoreline}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    if not key_events and raw_details:
        for d in raw_details:
            if not d.get("scoringPlay"):
                continue
            minute = str((d.get("clock") or {}).get("displayValue") or "").strip()
            athletes = d.get("athletesInvolved") or []
            scorer = str(athletes[0].get("shortName") or athletes[0].get("displayName") or "") if athletes else ""
            if not scorer:
                continue
            tid = f"espn_{(d.get('team') or {}).get('id') or ''}"
            is_home = True if tid == match.home_id else (False if tid == match.away_id else None)
            team_name = match.home_name if is_home is True else (match.away_name if is_home is False else "")
            iid = f"det_{minute}_{_ascii_token(scorer)}"
            scored_pairs_with_names.add(f"{hs}_{aws}")
            if iid in seen_inc:
                continue
            seen_inc.add(iid)
            if seeded_only:
                continue
            bracket_score = _format_bracket_score(match.home_name, hs, aws, match.away_name, is_home)
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:goal_scorer:{hs}_{aws}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_goals",
                    title=f"{minute} GOAL !! {team_name}".strip(),
                    body=f"⚽ {scorer}\n{bracket_score}",
                    attribution=attr,
                    launch_url=match.url,
                    toast_tag=f"g_{hs}_{aws}",
                    toast_group=group_id,
                )
            )

    for sp in scored_pairs_with_names:
        pending_goals.pop(sp, None)

    if not seeded_only and stype == "inprogress":
        try:
            cur_pair = f"{hs}_{aws}"
            home_up = int(hs) > int(prev_hs)
            away_up = int(aws) > int(prev_aws)
            if (home_up or away_up) and cur_pair not in scored_pairs_with_names and cur_pair not in pending_goals:
                is_home_s = True if home_up else False
                scoring_team = match.home_name if home_up else match.away_name
                bracket_score = _format_bracket_score(match.home_name, hs, aws, match.away_name, is_home_s)
                pending_goals[cur_pair] = scoring_team
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:goal_instant:{cur_pair}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_goals",
                        title=f"{sdesc} GOAL !! {scoring_team}".strip(),
                        body=bracket_score,
                        attribution=attr,
                        launch_url=match.url,
                        toast_tag=f"g_{cur_pair}",
                        toast_group=group_id,
                        silent_update=False,
                    )
                )
        except ValueError:
            pass

    next_state = {
        "status_type": stype,
        "status_desc": sdesc,
        "home_score": hs,
        "away_score": aws,
        "seen_inc": list(seen_inc)[-80:],
        "lineups_done": lineups_done,
        "scorers": scorers_list[-12:],
        "pending_goals": pending_goals,
    }
    return events, next_state


# ==============================================================================
# FOOTBALL: FOTMOB
# ==============================================================================
def _diff_fotmob_football(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    events: list[MatchEvent] = []
    header = details.get("header") or {}
    status = header.get("status") or {}
    teams = header.get("teams") or []
    content = details.get("content") or {}

    finished = bool(status.get("finished"))
    started = bool(status.get("started"))
    stype = "finished" if finished else ("inprogress" if started else "notstarted")
    reason = status.get("reason") or {}
    live_time = status.get("liveTime") or {}
    sdesc = str(live_time.get("short") or reason.get("short") or stype).replace("\u200e", "").replace("\u200f", "").strip()

    hs = str(teams[0].get("score")) if len(teams) >= 2 and teams[0].get("score") is not None else (match.home_score or "0")
    aws = str(teams[1].get("score")) if len(teams) >= 2 and teams[1].get("score") is not None else (match.away_score or "0")
    scoreline = f"{match.home_name} {hs} - {aws} {match.away_name}"
    x_sig = cross_provider_match_sig(match)
    attr = f"{match.league_name} • FotMob" if match.league_name else "FotMob"

    seeded_only = prev_state is None and stype in ("inprogress", "interrupted", "stumps")
    prev = prev_state or {}
    prev_type = prev.get("status_type", "notstarted")
    prev_desc = prev.get("status_desc", "")
    if prev_state and prev_type == "inprogress" and stype == "inprogress" and _is_stale_minute_regression(prev_desc, sdesc):
        return [], dict(prev_state)
    seen_inc: set[str] = set(prev.get("seen_inc", []))
    lineups_done = bool(prev.get("lineups_done", False))
    scorers_list: list[str] = list(prev.get("scorers", []))
    prev_hs = str(prev.get("home_score", "0"))
    prev_aws = str(prev.get("away_score", "0"))
    pending_goals: dict[str, str] = dict(prev.get("pending_goals", {}))
    group_id = _short_group(x_sig)

    lineup_obj = content.get("lineup") or {}
    has_lineup = bool(lineup_obj.get("lineup")) or bool(lineup_obj.get("homeTeam") and lineup_obj.get("awayTeam"))
    if not lineups_done and has_lineup:
        lineups_done = True
        if not seeded_only and stype in ("notstarted", "inprogress"):
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_lineups",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_lineups",
                    title=f"Lineups Announced: {match.home_name} vs {match.away_name}",
                    body="Starting XIs are out",
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    if not seeded_only and (stype != prev_type or sdesc != prev_desc):
        desc_l = sdesc.lower()
        if prev_type == "notstarted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_kickoff_1h",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_kickoff",
                    title=f"Kick-Off! {match.home_name} vs {match.away_name}",
                    body=f"1st Half underway\n{match.league_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif desc_l == "ht" or "half-time" in desc_l:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_ht",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_half_time",
                    title=f"Half-Time: {scoreline}",
                    body="1st Half complete",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif prev_desc.lower() == "ht" and stype == "inprogress" and desc_l != "ht":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_kickoff_2h",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_kickoff",
                    title=f"2nd Half Underway: {scoreline}",
                    body=f"{match.home_name} vs {match.away_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif any(k in desc_l for k in ("et", "pen")) and stype == "inprogress" and sdesc != prev_desc:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_et_{desc_l}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_extra_time_penalties",
                    title=f"{sdesc}: {scoreline}",
                    body=f"{match.home_name} vs {match.away_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif stype == "finished" and prev_type != "finished":
            summary = ", ".join(scorers_list[-4:]) if scorers_list else str(reason.get("long") or "Full-Time")
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:fb_ft",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_full_time",
                    title=f"Full-Time: {scoreline}",
                    body=summary,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    raw_evs = ((content.get("matchFacts") or {}).get("events") or {}).get("events") or []
    scored_pairs_with_names: set[str] = set()
    for ev in raw_evs:
        eid = str(ev.get("eventId") or ev.get("reactKey") or "")
        etype = str(ev.get("type") or "")
        if not eid or eid == "0" or etype in ("AddedTime", "Half", "Comment", "Substitution"):
            continue

        minute = _format_minute(ev.get("time"), ev.get("overloadTime"))
        player_name = str((ev.get("player") or {}).get("name") or ev.get("nameStr") or "").strip()
        assist_name = str(ev.get("assistInput") or ev.get("assistStr") or "").replace("assist by", "").strip()
        is_home = ev.get("isHome")
        team_name = match.home_name if is_home is True else (match.away_name if is_home is False else "")
        # FotMob Goal events store the PRE-goal score in homeScore/awayScore and the POST-goal score in newScore
        new_sc = ev.get("newScore")
        if isinstance(new_sc, list) and len(new_sc) >= 2 and new_sc[0] is not None and new_sc[1] is not None:
            ehs, eaws = new_sc[0], new_sc[1]
        else:
            ehs, eaws = ev.get("homeScore"), ev.get("awayScore")
        score_pair = f"{ehs}_{eaws}" if ehs is not None and eaws is not None else f"{hs}_{aws}"

        if etype == "Goal" and player_name:
            scored_pairs_with_names.add(score_pair)
            label = f"{player_name} {minute}".strip()
            if label not in scorers_list:
                scorers_list.append(label)

        if eid in seen_inc:
            continue
        if etype == "Goal" and not player_name:
            if not seeded_only:
                pending_goals.setdefault(score_pair, team_name)
            continue

        seen_inc.add(eid)
        if seeded_only:
            continue

        if etype == "Goal":
            is_og = bool(ev.get("ownGoal"))
            is_pen = "pen" in str(ev.get("goalDescription") or "").lower()
            tag = "OWN GOAL !!" if is_og else ("PENALTY GOAL !!" if is_pen else "GOAL !!")
            assist_txt = f" (Assist: {assist_name})" if assist_name else ""
            scorer_line = f"Own Goal by {player_name}" if is_og else f"{player_name}{assist_txt}"
            b_hs = ehs if ehs is not None else hs
            b_aws = eaws if eaws is not None else aws
            bracket_score = _format_bracket_score(match.home_name, b_hs, b_aws, match.away_name, is_home)
            was_pending = score_pair in pending_goals
            pending_goals.pop(score_pair, None)
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:goal_scorer:{score_pair}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_goals",
                    title=f"{minute} {tag} {team_name}".strip(),
                    body=f"⚽ {scorer_line}\n{bracket_score}",
                    attribution=attr,
                    launch_url=match.url,
                    is_urgent=not was_pending,
                    toast_tag=f"g_{score_pair}",
                    toast_group=group_id,
                    silent_update=was_pending,
                )
            )
        elif etype == "MissedPenalty":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:misspen:{minute}:{_ascii_token(player_name)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="football",
                    toggle_key="fb_missed_penalties",
                    title=f"Missed Penalty! {team_name} ({minute})",
                    body=f"{player_name or 'Penalty'} missed/saved\n{scoreline}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif etype == "Card":
            card_type = str(ev.get("card") or "")
            p_tok = _ascii_token(player_name)
            if card_type == "Yellow":
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:yc:{minute}:{p_tok}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_yellow_cards",
                        title=f"Yellow Card: {player_name} ({minute})",
                        body=f"{team_name} • {scoreline}",
                        attribution=attr,
                        launch_url=match.url,
                    )
                )
            elif card_type in ("Red", "YellowRed"):
                kind = "2nd Yellow -> Red Card" if card_type == "YellowRed" else "Straight Red Card"
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:rc:{minute}:{p_tok}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_red_cards",
                        title=f"RED CARD! {player_name} ({minute})",
                        body=f"{team_name} ({kind})\n{scoreline}",
                        attribution=attr,
                        launch_url=match.url,
                        is_urgent=True,
                    )
                )

    for sp in scored_pairs_with_names:
        pending_goals.pop(sp, None)

    if not seeded_only and stype == "inprogress":
        try:
            cur_pair = f"{hs}_{aws}"
            home_up = int(hs) > int(prev_hs)
            away_up = int(aws) > int(prev_aws)
            if (home_up or away_up) and cur_pair not in scored_pairs_with_names and cur_pair not in pending_goals:
                is_home_s = True if home_up else False
                scoring_team = match.home_name if home_up else match.away_name
                bracket_score = _format_bracket_score(match.home_name, hs, aws, match.away_name, is_home_s)
                pending_goals[cur_pair] = scoring_team
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:goal_instant:{cur_pair}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="football",
                        toggle_key="fb_goals",
                        title=f"{sdesc} GOAL !! {scoring_team}".strip(),
                        body=bracket_score,
                        attribution=attr,
                        launch_url=match.url,
                        toast_tag=f"g_{cur_pair}",
                        toast_group=group_id,
                        silent_update=False,
                    )
                )
        except ValueError:
            pass

    next_state = {
        "status_type": stype,
        "status_desc": sdesc,
        "home_score": hs,
        "away_score": aws,
        "seen_inc": list(seen_inc)[-80:],
        "lineups_done": lineups_done,
        "scorers": scorers_list[-12:],
        "pending_goals": pending_goals,
    }
    return events, next_state


# ==============================================================================
# CRICKET: SOFASCORE
# ==============================================================================
def _infer_limited_overs_cap(ev_obj: dict[str, Any], match: MatchSummary) -> int | None:
    """Return 20 or 50 for limited-overs matches when safely identifiable, else None."""
    periods = ev_obj.get("periods") or {}
    if "inning3" in periods or "inning4" in periods:
        return None
    tname = f"{match.league_name} {(ev_obj.get('tournament') or {}).get('name', '')}".lower()
    if any(k in tname for k in ("test", "ranji", "sheffield", "county championship", "plunket", "first-class")):
        return None
    if any(k in tname for k in ("t20", "twenty20", "ipl", "bbl", "big bash", "psl", "cpl", "sa20", "ilt20", "blast", "syed mushtaq", "wpl")):
        return 20
    if any(k in tname for k in ("odi", "one day", "one-day", "vijay hazare", "champions trophy")):
        return 50
    return None


def _overs_to_balls(overs_val: Any) -> int:
    try:
        s = str(overs_val or "0")
        if "." in s:
            whole, part = s.split(".", 1)
            return int(whole) * 6 + min(5, int(part[:1] or 0))
        return int(float(s)) * 6
    except ValueError:
        return 0


def _chase_rrr_line(innings: list[dict[str, Any]], max_overs: int | None) -> str:
    if len(innings) != 2 or not max_overs:
        return ""
    inn1_runs = int(innings[0].get("score") or 0)
    inn2 = innings[1]
    inn2_runs = int(inn2.get("score") or 0)
    target = inn1_runs + 1
    need = max(0, target - inn2_runs)
    balls_bowled = _overs_to_balls(inn2.get("overs"))
    balls_left = max(0, max_overs * 6 - balls_bowled)
    if need == 0:
        return "Target reached"
    if balls_left <= 0:
        return f"Need {need} (final ball)"
    rrr = (need * 6.0) / balls_left
    return f"Need {need} off {balls_left}b • RRR {rrr:.2f}"


def _find_bowler_figures(inn: dict[str, Any], bowler_name: str) -> str:
    if not bowler_name:
        return ""
    target = bowler_name.strip().lower()
    for bw in inn.get("bowlingLine", []):
        pl = bw.get("player") or {}
        names = {
            str(bw.get("playerName") or "").strip().lower(),
            str(pl.get("shortName") or "").strip().lower(),
            str(pl.get("name") or "").strip().lower(),
        }
        if target in names:
            wkts = int(bw.get("wicket") or 0)
            runs = int(bw.get("run") or 0)
            ov = bw.get("over")
            ov_txt = f", {ov} ov" if ov is not None else ""
            return f" ({wkts}/{runs}{ov_txt})"
    return ""


def _detect_cricket_session_break(state_txt: str, sdesc: str) -> str:
    """Return 'Stumps', 'Lunch', 'Dinner', or 'Tea' when a multi-day cricket session break is active."""
    combined = f"{state_txt} {sdesc}".lower()
    if re.search(r"\bstumps\b", combined):
        return "Stumps"
    if re.search(r"\blunch\b", combined):
        return "Lunch"
    if re.search(r"\bdinner\b", combined):
        return "Dinner"
    if re.search(r"\btea\b", combined):
        return "Tea"
    return ""


def _diff_cricket(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    events: list[MatchEvent] = []
    ev_obj = details.get("event") or match.raw or {}
    status = ev_obj.get("status") or {}
    stype = str(status.get("type") or match.status_type).lower()
    sdesc = str(status.get("description") or match.status_desc)
    note = str(ev_obj.get("note") or "")
    innings = details.get("innings") or []
    attr = f"{match.league_name} • Sofascore Cricket" if match.league_name else "Sofascore Cricket"
    x_sig = cross_provider_match_sig(match)

    seeded_only = prev_state is None and stype in ("inprogress", "interrupted", "stumps")
    prev = prev_state or {}
    prev_type = prev.get("status_type", "notstarted")
    prev_desc = prev.get("status_desc", "")
    toss_done = bool(prev.get("toss_done", False))
    bat_snap: dict[str, dict[str, Any]] = dict(prev.get("batters", {}))
    inn_count_prev = int(prev.get("inn_count", 0))
    inn_break_done = set(prev.get("inn_breaks", []))
    prev_sess_break = str(prev.get("session_break", ""))

    # 1. Toss & Playing XI
    toss_winner = ev_obj.get("tossWonByTeam") or {}
    toss_dec = ev_obj.get("tossDecision")
    lineups = details.get("lineups") or {}
    has_xi = bool(lineups.get("confirmed"))
    if not toss_done and (toss_dec or toss_winner or has_xi):
        toss_done = True
        if not seeded_only:
            wname = toss_winner.get("name") if isinstance(toss_winner, dict) else ""
            if wname and toss_dec:
                body = f"{wname} won the toss and elected to {toss_dec}"
            elif toss_dec:
                body = f"Toss decision: {toss_dec}"
            else:
                body = "Playing XIs announced"
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_toss",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_toss_xi",
                    title=f"Toss & XI: {match.home_name} vs {match.away_name}",
                    body=body,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    # 2. Match Start / Rain Delay / Innings Break / Result
    desc_l = sdesc.lower()
    prev_desc_l = prev_desc.lower()
    max_overs = _infer_limited_overs_cap(ev_obj, match)
    rrr_line = _chase_rrr_line(innings, max_overs)
    if not seeded_only:
        if prev_type == "notstarted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_start",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_start",
                    title=f"Match Started: {match.home_name} vs {match.away_name}",
                    body=f"{sdesc} • Play underway",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif ("super over" in desc_l or (max_overs in (20, 50) and len(innings) >= 3 and inn_count_prev < 3)) and sdesc != prev_desc:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_super_over:{len(innings)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_start",
                    title=f"SUPER OVER! {match.home_name} vs {match.away_name}",
                    body=sdesc or "Match tied — Super Over underway!",
                    attribution=attr,
                    launch_url=match.url,
                    is_urgent=True,
                )
            )
        if ("interrupted" in stype or any(k in desc_l for k in ("rain", "delay", "wet", "bad light", "suspended"))) and sdesc != prev_desc:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_delay:{desc_l}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_rain_delay",
                    title=f"Play Interrupted: {match.home_name} vs {match.away_name}",
                    body=note or sdesc,
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif ("interrupted" in prev_type or any(k in prev_desc_l for k in ("rain", "delay", "wet", "bad light"))) and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_resume:{len(innings)}:{desc_l}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_rain_delay",
                    title=f"Play Resumed! {match.home_name} vs {match.away_name}",
                    body=sdesc,
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        if stype == "finished" and prev_type != "finished":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_result",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_result",
                    title=f"Result: {match.display_scoreline}",
                    body=note or sdesc,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    sess_break = _detect_cricket_session_break("", sdesc)
    if not seeded_only and sess_break and sess_break != prev_sess_break:
        day_m = re.search(r"\bday\s+(\d+)\b", sdesc, re.I)
        day_tok = f"d{day_m.group(1)}" if day_m else f"i{len(innings)}"
        events.append(
            MatchEvent(
                dedupe_key=f"{x_sig}:cr_sess:{day_tok}:{sess_break.lower()}",
                provider=match.provider,
                match_id=match.match_id,
                sport="cricket",
                toggle_key="cr_session_breaks",
                title=f"{sess_break}: {match.display_scoreline}",
                body=note or sdesc or f"{sess_break} break called",
                attribution=attr,
                launch_url=match.url,
            )
        )

    # 3. Innings Break / Target, Wickets, Milestones & Boundaries
    new_bat_snap: dict[str, dict[str, Any]] = dict(bat_snap)
    for inn in innings:
        num = int(inn.get("number") or 1)
        bat_team = (inn.get("battingTeam") or {}).get("name") or "Batting Team"
        runs = int(inn.get("score") or 0)
        wkts = int(inn.get("wickets") or 0)
        overs = inn.get("overs") or "0"
        score_str = f"{runs}/{wkts} ({overs} ov)"

        # Innings break / target alert when inning 1 wraps or inning 2 appears
        if not seeded_only and num == 1 and ("innings break" in desc_l or (len(innings) > 1 and inn_count_prev <= 1)):
            if "1" not in inn_break_done:
                inn_break_done.add("1")
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:cr_break:1",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="cricket",
                        toggle_key="cr_innings_break",
                        title=f"Innings Break: {bat_team} {score_str}",
                        body=f"Target set: {runs + 1} runs to win",
                        attribution=attr,
                        launch_url=match.url,
                    )
                )

        for b in inn.get("battingLine", []):
            pl = b.get("player") or {}
            pid = str(pl.get("id") or pl.get("name") or "")
            if not pid:
                continue
            b_key = f"{num}:{pid}"
            pname = str(pl.get("shortName") or pl.get("name") or "Batter")
            b_runs = int(b.get("score") or 0)
            b_balls = int(b.get("balls") or 0)
            b_fours = int(b.get("fours") or 0)
            b_sixes = int(b.get("sixes") or 0)
            w_type = str(b.get("wicketTypeName") or "")
            w_bowler = str(b.get("wicketBowlerName") or "")
            w_catch = str(b.get("wicketCatchPlayer") or "")
            is_out = bool(w_type) or bool(b.get("out"))

            prev_b = bat_snap.get(b_key, {"runs": 0, "fours": 0, "sixes": 0, "out": False})

            if not seeded_only:
                # Wicket
                if is_out and not prev_b.get("out"):
                    dismissal = w_type or "Out"
                    if w_catch and w_bowler:
                        dismissal = f"c {w_catch} b {w_bowler}"
                    elif w_bowler:
                        dismissal = f"{w_type} b {w_bowler}".strip()
                    b_figs = _find_bowler_figures(inn, w_bowler)
                    extra_rrr = f"\n{rrr_line}" if (num == 2 and rrr_line) else ""
                    events.append(
                        MatchEvent(
                            dedupe_key=f"{x_sig}:cr_wkt:{b_key}",
                            provider=match.provider,
                            match_id=match.match_id,
                            sport="cricket",
                            toggle_key="cr_wickets",
                            title=f"WICKET! {bat_team} {score_str}",
                            body=f"{pname} {b_runs}({b_balls}) — {dismissal}{b_figs}{extra_rrr}",
                            attribution=attr,
                            launch_url=match.url,
                            is_urgent=True,
                        )
                    )

                # Milestones (50, 100, 150, 200)
                prev_runs = int(prev_b.get("runs", 0))
                for ms in (50, 100, 150, 200):
                    if prev_runs < ms <= b_runs:
                        label = "CENTURY!" if ms == 100 else ("FIFTY!" if ms == 50 else f"{ms} MILESTONE!")
                        extra_rrr = f"\n{rrr_line}" if (num == 2 and rrr_line) else ""
                        events.append(
                            MatchEvent(
                                dedupe_key=f"{x_sig}:cr_ms:{b_key}:{ms}",
                                provider=match.provider,
                                match_id=match.match_id,
                                sport="cricket",
                                toggle_key="cr_milestones",
                                title=f"{label} {pname} {b_runs}* ({b_balls}b)",
                                body=f"{bat_team} {score_str} • 4s: {b_fours}, 6s: {b_sixes}{extra_rrr}",
                                attribution=attr,
                                launch_url=match.url,
                            )
                        )

                # Boundaries (optional, default OFF)
                if b_sixes > int(prev_b.get("sixes", 0)):
                    events.append(
                        MatchEvent(
                            dedupe_key=f"{x_sig}:cr_6:{b_key}:{b_sixes}",
                            provider=match.provider,
                            match_id=match.match_id,
                            sport="cricket",
                            toggle_key="cr_boundaries",
                            title=f"SIX! {pname} ({b_runs}*)",
                            body=f"{bat_team} {score_str}",
                            attribution=attr,
                            launch_url=match.url,
                        )
                    )
                elif b_fours > int(prev_b.get("fours", 0)):
                    events.append(
                        MatchEvent(
                            dedupe_key=f"{x_sig}:cr_4:{b_key}:{b_fours}",
                            provider=match.provider,
                            match_id=match.match_id,
                            sport="cricket",
                            toggle_key="cr_boundaries",
                            title=f"FOUR! {pname} ({b_runs}*)",
                            body=f"{bat_team} {score_str}",
                            attribution=attr,
                            launch_url=match.url,
                        )
                    )

            new_bat_snap[b_key] = {
                "runs": b_runs,
                "fours": b_fours,
                "sixes": b_sixes,
                "out": is_out,
            }

    next_state = {
        "status_type": stype,
        "status_desc": sdesc,
        "toss_done": toss_done,
        "batters": new_bat_snap,
        "inn_count": len(innings),
        "inn_breaks": list(inn_break_done),
        "session_break": sess_break,
    }
    return events, next_state


def _diff_cricbuzz_cricket(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    """Diff live Cricbuzz scorecard/miniscore details against prev_state."""
    from app.providers.cricbuzz import norm_cricket_key

    events: list[MatchEvent] = []
    stype = str(details.get("stype") or match.status_type).lower()
    sdesc = str(details.get("status") or match.status_desc)
    state_txt = str(details.get("state") or "")
    innings = details.get("innings") or []
    bat_team = details.get("bat_team") or {}
    attr = f"{match.league_name} • Cricbuzz" if match.league_name else "Cricbuzz Cricket"
    x_sig = cross_provider_match_sig(match)

    seeded_only = prev_state is None and stype in ("inprogress", "interrupted", "stumps")
    prev = prev_state or {}
    prev_type = prev.get("status_type", "notstarted")
    toss_done = bool(prev.get("toss_done", False))
    bat_snap: dict[str, dict[str, Any]] = dict(prev.get("batters", {}))
    inn_count_prev = int(prev.get("inn_count", 0))
    inn_break_done = set(prev.get("inn_breaks", []))
    prev_sess_break = str(prev.get("session_break", ""))
    prev_wkts_map: dict[str, int] = dict(prev.get("inn_wkts", {}))
    last_wkt_prev = str(prev.get("last_wicket", ""))
    prev_sess_break = str(prev.get("session_break", ""))

    # Recompute clean tray home_score / away_score / minute_display from innings list
    hk = norm_cricket_key(match.home_name)
    ak = norm_cricket_key(match.away_name)
    h_parts: list[str] = []
    a_parts: list[str] = []
    for inn in innings:
        if not isinstance(inn, dict):
            continue
        bname = str(inn.get("batTeamName") or "")
        bk = norm_cricket_key(bname)
        sc = inn.get("score")
        wk = inn.get("wickets")
        if sc is None:
            continue
        lbl = f"{sc}" if (wk is None or int(wk) == 10) else f"{sc}/{wk}"
        if bk == hk or (hk and bk in hk) or (bk and hk in bk):
            h_parts.append(lbl)
        elif bk == ak or (ak and bk in ak) or (bk and ak in bk):
            a_parts.append(lbl)
    home_score_out = " & ".join(h_parts) if h_parts else match.home_score
    away_score_out = " & ".join(a_parts) if a_parts else match.away_score

    cur_inn = innings[-1] if innings and isinstance(innings[-1], dict) else {}
    cur_inn_id = str(cur_inn.get("inningsId") or len(innings) or 1)
    cur_bat_name = str(cur_inn.get("batTeamName") or bat_team.get("teamName") or "")
    cur_score = cur_inn.get("score") if cur_inn.get("score") is not None else bat_team.get("teamScore", 0)
    cur_wkts = int(cur_inn.get("wickets") if cur_inn.get("wickets") is not None else (bat_team.get("teamWkts") or 0))
    cur_overs = str(details.get("overs") or cur_inn.get("overs") or "")
    min_disp = "Stumps" if stype == "stumps" else (f"{cur_overs} ov" if cur_overs else (state_txt or match.minute_display))

    # 1. Toss
    toss = details.get("toss") or {}
    toss_w = str(toss.get("tossWinnerName") or "").strip()
    toss_dec = str(toss.get("decision") or "").strip()
    if not toss_done and toss_w:
        toss_done = True
        if not seeded_only:
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_toss",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_toss_xi",
                    title=f"Toss: {match.home_name} vs {match.away_name}",
                    body=f"{toss_w} won the toss" + (f" & chose to {toss_dec}" if toss_dec else ""),
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    # 2. Match Start / Rain / Innings Break / Result
    if not seeded_only and stype != prev_type:
        if prev_type == "notstarted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_start",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_start",
                    title=f"Match Underway: {match.home_name} vs {match.away_name}",
                    body=sdesc or match.league_name,
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif stype == "interrupted" and prev_type != "interrupted":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_delay:{len(innings)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_rain_delay",
                    title=f"Play Interrupted: {match.home_name} vs {match.away_name}",
                    body=sdesc or state_txt or "Match interrupted",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif prev_type == "interrupted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_resume:{len(innings)}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_rain_delay",
                    title=f"Play Resumed: {match.home_name} vs {match.away_name}",
                    body=sdesc or "Play resumed",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif stype == "finished" and prev_type != "finished":
            summary = f"{match.home_name} {home_score_out} vs {match.away_name} {away_score_out}".strip()
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_result",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_result",
                    title=f"Match Result: {match.home_name} vs {match.away_name}",
                    body=f"{sdesc}\n{summary}" if sdesc else summary,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    sess_break = _detect_cricket_session_break(state_txt, sdesc)
    if not seeded_only and sess_break and sess_break != prev_sess_break:
        day_m = re.search(r"\bday\s+(\d+)\b", sdesc, re.I)
        day_tok = f"d{day_m.group(1)}" if day_m else f"i{len(innings)}"
        if home_score_out and away_score_out:
            sc_line = f"{match.home_name} {home_score_out} - {away_score_out} {match.away_name}"
        elif home_score_out:
            sc_line = f"{match.home_name} {home_score_out} vs {match.away_name}"
        elif away_score_out:
            sc_line = f"{match.home_name} vs {match.away_name} {away_score_out}"
        else:
            sc_line = f"{match.home_name} vs {match.away_name}"
        events.append(
            MatchEvent(
                dedupe_key=f"{x_sig}:cr_sess:{day_tok}:{sess_break.lower()}",
                provider=match.provider,
                match_id=match.match_id,
                sport="cricket",
                toggle_key="cr_session_breaks",
                title=f"{sess_break}: {sc_line}",
                body=sdesc or f"{sess_break} break called",
                attribution=attr,
                launch_url=match.url,
            )
        )

    # 3. Innings Break / Target Set
    in_break = "innings break" in state_txt.lower() or "innings break" in sdesc.lower()
    if len(innings) > inn_count_prev and inn_count_prev >= 1:
        prev_inn = innings[inn_count_prev - 1]
        bkey = str(inn_count_prev)
        if bkey not in inn_break_done:
            inn_break_done.add(bkey)
            if not seeded_only:
                p_name = str(prev_inn.get("batTeamName") or "Team")
                p_sc = int(prev_inn.get("score") or 0)
                p_wk = prev_inn.get("wickets") or 0
                rev_t = int(details.get("revised_target") or 0)
                target = rev_t if rev_t > 0 else (p_sc + 1 if len(innings) == 2 and details.get("match_format", "").upper() != "TEST" else 0)
                t_line = f" • Target: {target}" if target > 0 else ""
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:cr_inn_break:{bkey}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="cricket",
                        toggle_key="cr_innings_break",
                        title=f"Innings Break: {p_name} {p_sc}/{p_wk}{t_line}",
                        body=sdesc or f"{p_name} finished on {p_sc}/{p_wk}",
                        attribution=attr,
                        launch_url=match.url,
                    )
                )
    elif in_break and str(len(innings)) not in inn_break_done and cur_inn:
        bkey = str(len(innings))
        inn_break_done.add(bkey)
        if not seeded_only:
            target = int(details.get("revised_target") or (int(cur_score or 0) + 1))
            t_line = f" • Target: {target}" if len(innings) == 1 and details.get("match_format", "").upper() != "TEST" else ""
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:cr_inn_break:{bkey}",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport="cricket",
                    toggle_key="cr_innings_break",
                    title=f"Innings Break: {cur_bat_name} {cur_score}/{cur_wkts}{t_line}",
                    body=sdesc or f"{cur_bat_name} innings complete",
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    # 4. Wickets
    prev_w = int(prev_wkts_map.get(cur_inn_id, cur_wkts if seeded_only else 0))
    last_wkt = str(details.get("last_wicket") or "").strip()
    if not seeded_only and cur_wkts > prev_w:
        bowler = details.get("bowler") or {}
        b_name = str(bowler.get("name") or "")
        b_fig = f" • Bowler: {b_name} ({bowler.get('wickets', 0)}/{bowler.get('runs', 0)})" if b_name else ""
        ov_txt = f" ({cur_overs} ov)" if cur_overs else ""
        body_txt = last_wkt if (last_wkt and last_wkt != last_wkt_prev) else f"Wicket #{cur_wkts} falls{b_fig}"
        events.append(
            MatchEvent(
                dedupe_key=f"{x_sig}:cr_wkt:{cur_inn_id}_{cur_wkts}",
                provider=match.provider,
                match_id=match.match_id,
                sport="cricket",
                toggle_key="cr_wickets",
                title=f"WICKET! {cur_bat_name} {cur_score}/{cur_wkts}{ov_txt}",
                body=body_txt,
                attribution=attr,
                launch_url=match.url,
                is_urgent=True,
            )
        )
    prev_wkts_map[cur_inn_id] = cur_wkts

    # 5. Batter Milestones (50 / 100 / 150 / 200) & Boundaries (4s / 6s)
    new_bat_snap: dict[str, dict[str, Any]] = dict(bat_snap)
    for b in (details.get("striker"), details.get("non_striker")):
        if not isinstance(b, dict) or not b.get("name"):
            continue
        b_name = str(b["name"]).strip()
        b_key = str(b.get("id") or _ascii_token(b_name))
        b_runs = int(b.get("runs") or 0)
        b_balls = int(b.get("balls") or 0)
        b_fours = int(b.get("fours") or 0)
        b_sixes = int(b.get("sixes") or 0)
        b_sr = str(b.get("strikeRate") or "")

        old = bat_snap.get(b_key, {"runs": 0, "fours": 0, "sixes": 0})
        old_runs = int(old.get("runs", 0))
        if not seeded_only:
            for milestone in (50, 100, 150, 200):
                if old_runs < milestone <= b_runs:
                    ov_txt = f" ({cur_overs} ov)" if cur_overs else ""
                    events.append(
                        MatchEvent(
                            dedupe_key=f"{x_sig}:cr_ms:{b_key}:{milestone}",
                            provider=match.provider,
                            match_id=match.match_id,
                            sport="cricket",
                            toggle_key="cr_milestones",
                            title=f"{milestone}! {b_name} {b_runs}* ({b_balls}b)",
                            body=f"{cur_bat_name} {cur_score}/{cur_wkts}{ov_txt} • {b_fours}x4 {b_sixes}x6" + (f" • SR {b_sr}" if b_sr else ""),
                            attribution=attr,
                            launch_url=match.url,
                        )
                    )
            if b_sixes > int(old.get("sixes", 0)):
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:cr_6:{b_key}:{b_sixes}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="cricket",
                        toggle_key="cr_boundaries",
                        title=f"SIX! {b_name} ({b_runs}*)",
                        body=f"{cur_bat_name} {cur_score}/{cur_wkts}",
                        attribution=attr,
                        launch_url=match.url,
                    )
                )
            elif b_fours > int(old.get("fours", 0)):
                events.append(
                    MatchEvent(
                        dedupe_key=f"{x_sig}:cr_4:{b_key}:{b_fours}",
                        provider=match.provider,
                        match_id=match.match_id,
                        sport="cricket",
                        toggle_key="cr_boundaries",
                        title=f"FOUR! {b_name} ({b_runs}*)",
                        body=f"{cur_bat_name} {cur_score}/{cur_wkts}",
                        attribution=attr,
                        launch_url=match.url,
                    )
                )
        new_bat_snap[b_key] = {"runs": b_runs, "fours": b_fours, "sixes": b_sixes}

    next_state = {
        "status_type": stype,
        "status_desc": sdesc,
        "home_score": home_score_out,
        "away_score": away_score_out,
        "minute_display": min_disp,
        "toss_done": toss_done,
        "batters": new_bat_snap,
        "inn_count": len(innings),
        "inn_breaks": list(inn_break_done),
        "inn_wkts": prev_wkts_map,
        "last_wicket": last_wkt,
        "session_break": sess_break,
    }
    return events, next_state


# ==============================================================================
# F1 / MOTORSPORT & OTHER SPORTS
# ==============================================================================
def _diff_other_sport(
    match: MatchSummary,
    details: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> tuple[list[MatchEvent], dict[str, Any]]:
    events: list[MatchEvent] = []
    ev_obj = details.get("event") or match.raw or {}
    status = ev_obj.get("status") or {}
    stype = str(status.get("type") or match.status_type).lower()
    sdesc = str(status.get("description") or match.status_desc)
    note = str(ev_obj.get("note") or "")
    x_sig = cross_provider_match_sig(match)
    attr = f"{match.league_name} • Sofascore" if match.league_name else "Sofascore"

    seeded_only = prev_state is None and stype in ("inprogress", "interrupted", "stumps")
    prev = prev_state or {}
    prev_type = prev.get("status_type", "notstarted")

    if not seeded_only:
        if prev_type == "notstarted" and stype == "inprogress":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:other_start",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport=match.sport,
                    toggle_key="other_session_start",
                    title=f"Session Started: {match.home_name}" + (f" vs {match.away_name}" if match.away_name else ""),
                    body=f"{sdesc} • {match.league_name}",
                    attribution=attr,
                    launch_url=match.url,
                )
            )
        elif stype == "finished" and prev_type != "finished":
            events.append(
                MatchEvent(
                    dedupe_key=f"{x_sig}:other_result",
                    provider=match.provider,
                    match_id=match.match_id,
                    sport=match.sport,
                    toggle_key="other_final_result",
                    title=f"Final Result: {match.display_scoreline}",
                    body=note or sdesc,
                    attribution=attr,
                    launch_url=match.url,
                )
            )

    return events, {"status_type": stype, "status_desc": sdesc}
