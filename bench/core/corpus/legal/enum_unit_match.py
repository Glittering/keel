class Flag:
    class On:
        pass
    class Off:
        pass


def code(f: Flag) -> int:
    match f:
        case Flag.On():
            return 1
        case Flag.Off():
            return 0


def main() -> int:
    return code(Flag.On())
