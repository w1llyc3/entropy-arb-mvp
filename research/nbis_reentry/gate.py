"""Small offline deadline-reentry gate. A missing quote is not a low signal."""
from decimal import Decimal


class DeadlineReentryGate:
    def __init__(self, threshold, checkpoint=None):
        self.threshold = Decimal(threshold)
        self.state = "READY"
        self.last_epoch = None
        self.events = []
        if checkpoint is not None:
            if checkpoint["state"] not in ("READY", "WAIT_FOR_LOW", "WAIT_FOR_HIGH"):
                raise ValueError("invalid gate checkpoint")
            self.state = checkpoint["state"]
            self.last_epoch = checkpoint["last_epoch"]

    def checkpoint(self):
        return dict(state=self.state, last_epoch=self.last_epoch)

    def after_deadline(self, net_signal, epoch):
        self.last_epoch = epoch
        self.state = "WAIT_FOR_LOW" if net_signal >= self.threshold else "WAIT_FOR_HIGH"
        self.events.append(dict(epoch=epoch, kind="DEADLINE_FLAT_GATE_ARMED", state=self.state,
                                net_signal_bps=net_signal))

    def observe(self, net_signal, epoch):
        if net_signal is None:
            return self.state == "READY"
        if self.last_epoch is not None and epoch <= self.last_epoch:
            return self.state == "READY"
        self.last_epoch = epoch
        if self.state == "WAIT_FOR_LOW" and net_signal < self.threshold:
            self.state = "WAIT_FOR_HIGH"
            self.events.append(dict(epoch=epoch, kind="VALID_SIGNAL_BELOW_THRESHOLD", net_signal_bps=net_signal))
        elif self.state == "WAIT_FOR_HIGH" and net_signal >= self.threshold:
            self.state = "READY"
            self.events.append(dict(epoch=epoch, kind="VALID_SIGNAL_RETRIGGERED", net_signal_bps=net_signal))
        return self.state == "READY"
