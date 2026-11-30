"""PIR-driven camera wake with a bounded no-motion grace period."""


class CameraPower:
    def __init__(self, delay):
        self.delay = delay
        self.active = False
        self.pir = None
        self.inactive_since = None

    def update(self, value, now):
        before = self.active
        self.pir = value
        if value is True:
            self.active = True
            self.inactive_since = None
        elif self.active:
            if self.inactive_since is None:
                self.inactive_since = now
            if now - self.inactive_since + 1e-9 >= self.delay:
                self.active = False
        return self.active != before

    def snapshot(self, now):
        state = 'active' if self.pir is True else 'holding' if self.active else (
            'waiting_pir' if self.pir is None else 'sleeping')
        remaining = max(0, self.delay - (now - self.inactive_since)) if (
            self.active and self.inactive_since is not None) else None
        return {'mode': 'pir', 'active': self.active, 'state': state,
                'pir': self.pir, 'off_delay_sec': self.delay,
                'shutdown_in_sec': round(remaining, 1) if remaining is not None else None}
