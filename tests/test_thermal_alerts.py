import unittest

from house_climate.thermal_alerts import (
    INCIDENT, RECOVERY, STALE_SECONDS, ThermalRecorderAlerts,
)


class ThermalRecorderAlertsTest(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.events = []
        self.active = {}
        self.monitor = ThermalRecorderAlerts(self, clock=lambda: self.now)

    def update(self, key, active, title, message):
        # A repeated active condition doesn't start a new AlertManager incident.
        if active != (key in self.active):
            self.events.append((key, active))
        if active:
            self.active[key] = (title, message)
        else:
            self.active.pop(key, None)

    def check(self, time, commits=0, **status):
        self.now = time
        self.monitor.check({"committed_records": commits, **status})

    def test_budget_incident_is_quiet_for_fifteen_minutes_and_deduplicated(self):
        status = dict(status="error", error="OSError", error_reason="storage_budget")
        self.check(STALE_SECONDS - 1, **status)
        self.assertEqual(self.events, [])
        self.check(STALE_SECONDS, **status)
        self.check(STALE_SECONDS + 30, **status)
        self.assertEqual(self.events, [(INCIDENT, True)])
        self.assertIn("storage budget was reached", self.active[INCIDENT][1])

    def test_recent_write_resets_timer_and_recovers_only_with_new_write(self):
        self.check(60, 1, status="recording")
        self.check(60 + STALE_SECONDS - 1, 1, status="recording")
        self.assertEqual(self.events, [])
        self.check(60 + STALE_SECONDS, 1, status="recording")
        self.check(60 + STALE_SECONDS + 30, 1, status="recording")
        self.assertEqual(self.events, [(INCIDENT, True)])
        self.check(60 + STALE_SECONDS + 60, 2, status="recording")
        self.check(60 + STALE_SECONDS + 90, 3, status="recording")
        self.assertEqual(self.events, [(INCIDENT, True), (INCIDENT, False), (RECOVERY, True)])

    def test_backup_pause_does_not_open_or_resolve_alert(self):
        self.check(STALE_SECONDS, status="recording", backup_paused=True)
        self.check(STALE_SECONDS + 30, status="recording", backup_paused=True)
        self.check(2 * STALE_SECONDS + 29, status="recording")
        self.assertEqual(self.events, [])
        self.check(2 * STALE_SECONDS + 30, status="recording")
        self.check(2 * STALE_SECONDS + 60, status="recording", backup_paused=True)
        self.assertEqual(self.events, [(INCIDENT, True)])

    def test_failed_start_alerts_without_any_commits(self):
        self.check(STALE_SECONDS, status="unavailable")
        self.assertIn("could not start", self.active[INCIDENT][1])
