"""Observe an owned process exiting without releasing the identifier used to signal its group."""

import os
import select
import time


class ProcessExit:
    """Observe a child exiting without reaping its PID while the group can be signaled."""

    def __init__(self, process):
        self.process = process
        self.queue = None
        self.exited = False
        if not hasattr(os, "waitid"):   # Python before 3.13 on macOS
            self.queue = select.kqueue()
            try:
                event = select.kevent(process.pid, filter=select.KQ_FILTER_PROC,
                                      flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)
                self.queue.control([event], 0)
            except ProcessLookupError:
                # An already exited child may have left the queue before registration. It is still unreaped.
                self.exited = True
            except BaseException:
                self.queue.close()
                raise

    def wait(self, timeout=None):
        """True if the child exited within the timeout, or another caller has already reaped it."""
        try:
            return self._wait(timeout)
        except ChildProcessError:
            self.exited = True
            return True

    def _wait(self, timeout):
        if self.exited:
            return True
        if self.queue is not None:
            self.exited = bool(self.queue.control(None, 1, timeout))
        elif timeout is None:
            self.exited = bool(os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT))
        else:
            deadline = time.monotonic() + timeout
            while True:
                if os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
                    self.exited = True
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                time.sleep(min(0.05, left))
        return self.exited

    def close(self):
        if self.queue is not None:
            self.queue.close()
