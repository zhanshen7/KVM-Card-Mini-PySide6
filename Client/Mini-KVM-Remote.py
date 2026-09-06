import datetime
import os
import sys
import traceback

ARGV_PATH = os.path.dirname(os.path.abspath(sys.argv[0]))


def error_log(message: str) -> None:
    with open(
        os.path.join(ARGV_PATH, "remote-client-error.log"),
        "w",
        encoding="utf-8",
    ) as error_file:
        timestamp = (
            datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat()
        )
        error_file.write(f"Error Occurred at {timestamp}:\n{message}\n")


try:
    from remote_client import main

    raise SystemExit(main())
except SystemExit:
    raise
except Exception:  # noqa: BLE001 -- record every unhandled application exception.
    error_log(traceback.format_exc())
    raise SystemExit(1) from None
