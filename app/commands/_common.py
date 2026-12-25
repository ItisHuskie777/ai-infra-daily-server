# The exit codes of every version 4 command. argparse itself exits with USAGE.
OK = 0
FAILED = 1
USAGE = 2
CONFIGURATION = 3


def not_implemented(command: str) -> int:
    print(f"aid {command}: not implemented yet")

    return FAILED
