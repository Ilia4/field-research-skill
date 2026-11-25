#!/usr/bin/env python3
"""Offline installation smoke test. No network, credentials, or user data."""
import argparse
import os
import subprocess
import tempfile
import zipfile


def run(python, helper, env, *args):
    done = subprocess.run([python, helper, *map(str, args)], env=env, text=True,
                          capture_output=True, timeout=60)
    if done.returncode:
        raise SystemExit(f"self-test failed: {' '.join(map(str, args))}\n{done.stdout}\n{done.stderr}")
    return done.stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", required=True)
    parser.add_argument("--helper", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="field-research-test-") as tmp:
        env = dict(os.environ, FR_HOME=tmp, FR_DB=os.path.join(tmp, "test.db"),
                   FR_EXPORTS=os.path.join(tmp, "exports"), FR_PLATFORM="standalone")
        out = run(args.python, args.helper, env, "new", "offline smoke test", "--target", 1,
                  "--required", "name,type", "--output", "xlsx")
        if "TASK 1 created" not in out:
            raise SystemExit("self-test did not create task 1")
        run(args.python, args.helper, env, "add", 1, "Test object", "--type", "test")
        exported = run(args.python, args.helper, env, "export", 1)
        media = next((line[6:] for line in exported.splitlines() if line.startswith("MEDIA:")), "")
        if not media or not zipfile.is_zipfile(media):
            raise SystemExit("self-test did not create a valid XLSX")
    print("Offline self-test: OK")


if __name__ == "__main__":
    main()
