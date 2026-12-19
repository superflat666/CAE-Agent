"""One-use, per-card approval capability. Does not isolate generated code."""
import secrets


class ConfirmationGate:
    def arm_confirmation(self, future, options):
        self.pending = future
        self.pending_options = tuple(options)
        self.pending_token = self.turn_id + "_" + secrets.token_hex(16)
        return self.pending_token

    def clear_confirmation(self):
        self.pending = None
        self.pending_token = None
        self.pending_options = ()

    def confirm(self, token, decision, comment="", by="web"):
        if (not token or token != self.pending_token or self.pending is None
                or decision not in self.pending_options or self.pending.done()):
            return False
        self.pending.set_result({"decision": decision, "comment": comment, "by": by})
        return True
