"""An argument parser for commands that return an exit code to their caller."""

import argparse
import sys


class ArgumentExit(Exception):
    """Help was printed or the arguments were rejected."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class ReturningParser(argparse.ArgumentParser):
    def exit(self, status=0, message=None):
        if message and sys.stderr is not None:
            sys.stderr.write(message)
        raise ArgumentExit(status)
