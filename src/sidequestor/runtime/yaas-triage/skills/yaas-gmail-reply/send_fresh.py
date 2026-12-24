#!/usr/bin/env python3
# Copyright 2026 Circle Internet Group, Inc. All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Send a fresh, non-reply Gmail message through the native gws helper."""

import argparse
import json
import os
import subprocess
import sys
from email.utils import parseaddr

import gmail_policy


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--to", required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--body-file", required=True)
    parser.add_argument("--quest-id", default="")
    parser.add_argument("--approval-id", default="")
    parser.add_argument("--approval-spec", action="store_true",
                        help="print the approval a reviewer must grant for this exact email")
    args = parser.parse_args()

    sender = os.environ.get("SIDEQUESTOR_FROM_EMAIL") or os.environ.get("YAAS_FROM_EMAIL")
    if not sender:
        parser.error("SIDEQUESTOR_FROM_EMAIL not set")
    sender_address = parseaddr(sender)[1]
    if not sender_address:
        parser.error("SIDEQUESTOR_FROM_EMAIL must contain a valid email address")

    with open(args.body_file, "r", encoding="utf-8") as body_file:
        body = body_file.read()

    target = {"surface": "gmail", "action": "send", "to": args.to, "subject": args.subject}
    if args.approval_spec:
        print(json.dumps(gmail_policy.approval_spec(target, body), ensure_ascii=False))
        return
    reason = gmail_policy.send_policy_reason(args.quest_id, args.approval_id, target, body)
    if reason:
        print(f"ERROR: send denied: {reason}", file=sys.stderr)
        raise SystemExit(1)

    gws = os.environ.get("GWS_BIN", "gws")
    # `--flag=value` throughout: gws rejects a separate value that starts with "-".
    command = [
        gws, "gmail", "+send", f"--to={args.to}", f"--subject={args.subject}",
        f"--body={body}", f"--from={sender_address}",
    ]
    from action_guard import writing
    with writing(gmail_policy.REPO_ROOT, ["gmail", args.to.lower()], command[1:], args.approval_id) as finish:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        except FileNotFoundError as exc:
            finish("rejected")
            print(f"ERROR: gws executable not found: {exc.filename}", file=sys.stderr)
            raise SystemExit(1)
        except OSError as exc:
            finish("rejected")
            print(f"ERROR: could not run gws: {exc}", file=sys.stderr)
            raise SystemExit(1)
        except subprocess.TimeoutExpired:
            print(
                "ERROR: gws send timed out; delivery outcome may be unknown, do not retry blindly",
                file=sys.stderr,
            )
            raise SystemExit(1)

        if result.returncode != 0:
            if result.stdout.strip():
                print(result.stdout.strip(), file=sys.stderr)
            if result.stderr.strip():
                print(result.stderr.strip(), file=sys.stderr)
            raise SystemExit(result.returncode)

        finish()
    print(result.stdout.strip())


if __name__ == "__main__":
    main()
