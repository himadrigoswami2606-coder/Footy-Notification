"""Native Windows 11 Toast Notifications via WinRT XML + PowerShell (zero extra RAM)."""

from __future__ import annotations

import base64
import logging
import subprocess
import threading
import xml.sax.saxutils as saxutils
from pathlib import Path

from app.config import APP_DISPLAY_NAME, AUMID, ICON_PNG_PATH, register_aumid
from app.sounds import play_sound_async

log = logging.getLogger(__name__)

# Fallback built-in Windows AUMID if custom HKCU AUMID is suppressed by shell policy
PS_FALLBACK_AUMID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
CREATE_NO_WINDOW = 0x08000000


class WindowsToastNotifier:
    """Sends native Windows 11 Action Center toast notifications asynchronously."""

    def __init__(self, icon_path: Path = ICON_PNG_PATH) -> None:
        self.icon_path = icon_path
        self._lock = threading.Lock()
        register_aumid()

    def send(
        self,
        title: str,
        body: str,
        attribution: str = "",
        launch_url: str = "",
        sound: bool = True,
        sound_id: str = "win_default",
        volume: int = 40,
        scenario: str = "default",
        tag: str = "",
        group: str = "",
    ) -> None:
        """Dispatch a toast notification on a daemon thread so polling never blocks."""
        t = threading.Thread(
            target=self._send_sync,
            args=(title, body, attribution, launch_url, sound, sound_id, volume, scenario, tag, group),
            daemon=True,
        )
        t.start()

    def send_blocking(
        self,
        title: str,
        body: str,
        attribution: str = "",
        launch_url: str = "",
        sound: bool = True,
        sound_id: str = "win_default",
        volume: int = 40,
        scenario: str = "default",
        tag: str = "",
        group: str = "",
    ) -> tuple[bool, str]:
        """Send synchronously and return (ok, error_message) for UI test button."""
        return self._send_sync(title, body, attribution, launch_url, sound, sound_id, volume, scenario, tag, group)

    def _build_toast_xml(
        self,
        title: str,
        body: str,
        attribution: str,
        launch_url: str,
        sound: bool,
        scenario: str,
    ) -> str:
        esc = saxutils.escape
        launch_attr = ""
        actions_xml = ""
        if launch_url:
            safe_url = saxutils.quoteattr(launch_url)
            launch_attr = f' launch={safe_url} activationType="protocol"'
            actions_xml = (
                f"<actions>"
                f'<action content="Open Match" arguments={safe_url} activationType="protocol"/>'
                f"</actions>"
            )

        icon_xml = ""
        if self.icon_path.exists():
            icon_uri = saxutils.quoteattr(self.icon_path.resolve().as_uri())
            icon_xml = f'<image placement="appLogoOverride" hint-crop="circle" src={icon_uri}/>'

        attr_xml = (
            f'<text placement="attribution">{esc(attribution)}</text>'
            if attribution
            else f'<text placement="attribution">{esc(APP_DISPLAY_NAME)}</text>'
        )

        audio_xml = (
            '<audio src="ms-winsoundevent:Notification.Default"/>'
            if sound
            else '<audio silent="true"/>'
        )

        # Split body into up to 3 lines for clean Windows 11 toast formatting
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()][:3]
        body_nodes = "".join(f"<text>{esc(ln)}</text>" for ln in lines)

        return (
            f'<toast duration="short"{launch_attr}>'
            f"<visual>"
            f'<binding template="ToastGeneric">'
            f"{icon_xml}"
            f"<text>{esc(title)}</text>"
            f"{body_nodes}"
            f"{attr_xml}"
            f"</binding>"
            f"</visual>"
            f"{actions_xml}"
            f"{audio_xml}"
            f"</toast>"
        )

    def _send_sync(
        self,
        title: str,
        body: str,
        attribution: str,
        launch_url: str,
        sound: bool,
        sound_id: str,
        volume: int,
        scenario: str,
        tag: str = "",
        group: str = "",
    ) -> tuple[bool, str]:
        use_os_toast_sound = bool(sound and sound_id == "win_default")
        xml_str = self._build_toast_xml(title, body, attribution, launch_url, use_os_toast_sound, scenario)
        xml_b64 = base64.b64encode(xml_str.encode("utf-8")).decode("ascii")
        safe_tag = "".join(ch for ch in tag if ch.isalnum() or ch in ("_", "-"))[:60]
        safe_group = "".join(ch for ch in group if ch.isalnum() or ch in ("_", "-"))[:60]
        tag_lines = ""
        if safe_tag:
            tag_lines += f"$toast.Tag = '{safe_tag}'\n"
        if safe_group:
            tag_lines += f"$toast.Group = '{safe_group}'\n"

        if sound and sound_id not in ("silent", "win_default"):
            play_sound_async(sound_id, volume=volume)

        ps_script = f"""
$ErrorActionPreference = 'Stop'
$xmlText = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xmlText)
$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)
{tag_lines}try {{
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{AUMID}').Show($toast)
}} catch {{
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{PS_FALLBACK_AUMID}').Show($toast)
}}
"""
        encoded_cmd = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        try:
            with self._lock:
                res = subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-NonInteractive",
                        "-WindowStyle",
                        "Hidden",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-EncodedCommand",
                        encoded_cmd,
                    ],
                    creationflags=CREATE_NO_WINDOW,
                    capture_output=True,
                    text=True,
                    timeout=12,
                )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "Unknown toast error").strip()
                log.warning("Toast failed: %s", err)
                return False, err
            return True, ""
        except Exception as exc:
            log.exception("Failed to send toast notification")
            return False, str(exc)
