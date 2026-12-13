#!/usr/bin/env python3
"""Stand-in for claude-api-run in the offline tests: no key, no model, no network.

The tests copy this file to a temporary directory as an executable and write `behaviour.json`
beside it. It records what it was given in `record.json` and replays the behaviour:

    exit_code     the exit status (default 0)
    stdout, stderr text printed (default empty)
    report        the Claude result object the real wrapper would write to PATH.json
                  (null: write no report)
    verdict       an object; its JSON text becomes report["result"]
    result_text   exact text for report["result"], taking precedence over verdict
    raw_report    exact text written to PATH.json instead of any report (a malformed report)
"""
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BEHAVIOUR = HERE / "behaviour.json"
RECORD = HERE / "record.json"


def split_arguments(argv):
    """(options before `--`, arguments after it) for `run --name N --brief F ... -- native...`."""
    arguments = argv[2:]
    separator = arguments.index("--") if "--" in arguments else len(arguments)
    head = arguments[:separator]
    return dict(zip(head[::2], head[1::2])), arguments[separator + 1:]


def files_under(root):
    return sorted(str(path.relative_to(root)) for path in Path(root).rglob("*") if path.is_file())


def result_text(behaviour):
    if behaviour.get("result_text") is not None:
        return behaviour["result_text"]
    if behaviour.get("verdict") is not None:
        return json.dumps(behaviour["verdict"])
    return behaviour["report"].get("result", "")


def write_report(base, options, behaviour):
    report = {**behaviour["report"], "result": result_text(behaviour),
              "launcher": {"model": options["--model"], "reasoning_effort": None}}
    Path(base + ".json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    Path(base + ".md").write_text(report["result"], encoding="utf-8")


def main(argv):
    behaviour = json.loads(BEHAVIOUR.read_text(encoding="utf-8"))
    options, native = split_arguments(argv)
    run_dir = Path(options["--cwd"])
    root = run_dir.parent
    record = {
        "argv": argv, "native": native, "env": dict(os.environ), "process_cwd": os.getcwd(),
        "brief_path": options["--brief"], "report_base": options["--report"],
        "brief_text": Path(options["--brief"]).read_text(encoding="utf-8"),
        "run_dir": str(run_dir), "run_dir_listing": sorted(path.name for path in run_dir.iterdir()),
        "root": str(root), "root_mode": root.stat().st_mode & 0o777,
    }
    if behaviour.get("raw_report") is not None:
        Path(options["--report"] + ".json").write_text(behaviour["raw_report"], encoding="utf-8")
    elif behaviour.get("report") is not None:
        write_report(options["--report"], options, behaviour)
    record["root_files"] = files_under(root)
    RECORD.write_text(json.dumps(record), encoding="utf-8")
    sys.stdout.write(behaviour.get("stdout", ""))
    sys.stderr.write(behaviour.get("stderr", ""))
    return behaviour.get("exit_code", 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
