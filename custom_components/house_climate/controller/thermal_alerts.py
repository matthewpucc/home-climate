"""Noncritical storage watchdog, independent of the recorder and control loop."""
from __future__ import annotations

import time

STALE_SECONDS = 15 * 60
CHECK_SECONDS = 30
INCIDENT = "thermal_recording_stale"
RECOVERY = "thermal_recording_resumed"

_REASONS = {
    "storage_budget": "The thermal-history storage budget was reached.",
    "disk_reserve": "Free disk space is below the recorder's minimum reserve.",
}


class ThermalRecorderAlerts:
    """Poll bounded diagnostics without accessing the database or worker."""

    def __init__(self, alerts, *, clock=time.monotonic):
        self.alerts = alerts
        self.clock = clock
        self._since_progress = clock()
        self._commits = 0
        self._open = False

    def check(self, status):
        now = self.clock()
        if status.get("backup_paused"):
            # Do not open or clear an incident during an intentional pause.
            # Allow a full grace period for recording to restart after it.
            self._since_progress = now
            return
        commits = status.get("committed_records", 0)
        if commits > self._commits:
            self._commits = commits
            self._since_progress = now
            if self._open and status.get("status") == "recording":
                self._open = False
                self.alerts.update(INCIDENT, False, "", "")
                self.alerts.update(
                    RECOVERY, True, "Home Climate thermal recording resumed",
                    "A new thermal-history write succeeded. The history gap remains.")
            return
        if now - self._since_progress < STALE_SECONDS:
            return

        error = status.get("error")
        reason = _REASONS.get(status.get("error_reason"))
        if not reason:
            if status.get("status") == "unavailable":
                reason = "The thermal recorder could not start."
            elif error:
                reason = f"The recorder reported {error}. See Home Climate diagnostics."
            else:
                reason = "The recorder stopped committing new evidence."
        if not self._open:
            self.alerts.update(RECOVERY, False, "", "")
            self._open = True
        self.alerts.update(
            INCIDENT, True, "Home Climate thermal recording stalled",
            "No thermal-history write has succeeded for at least 15 minutes. "
            f"{reason} Normal climate control is unaffected; fan trials require healthy recording.")
