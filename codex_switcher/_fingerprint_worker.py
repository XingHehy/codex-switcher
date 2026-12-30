"""Run the Python lmfpd SDK and Codex in one disposable process group."""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def main(exe, model, effort, cache):
    import lmfpd

    detector = lmfpd.load(cache=cache)

    def sample(challenge):
        # A separate cwd and output file for each parallel challenge.
        work = Path(challenge["id"])
        work.mkdir(mode=0o700)
        args = [exe, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                "--ignore-user-config", "-c", 'cli_auth_credentials_store="file"',
                "--web-search", "disabled", "--no-subagents", "--no-read-memories",
                "--model", model, "--effort", effort, "--output-last-message", "reply", "-"]
        subprocess.run(args, cwd=work, input=challenge["prompt"].encode(), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return dict(text=(work / "reply").read_text(encoding="utf-8"),
                    expected_count=challenge["expected_count"])

    with ThreadPoolExecutor(3) as pool:
        outputs = list(pool.map(sample, lmfpd.generate_challenges(3)))
    analysis = detector.analyze(outputs, strict=True)
    if analysis["decision"] == "scored" and not any(
            row["model"].casefold() == model.casefold() for row in analysis["results"]):
        # A closed-set classifier cannot identify a model outside its bank.
        sys.exit(3)
    print(json.dumps(analysis, allow_nan=False))


if __name__ == "__main__":
    main(*sys.argv[1:])
