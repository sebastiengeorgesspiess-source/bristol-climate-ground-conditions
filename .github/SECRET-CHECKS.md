# Before publishing

Run these commands once in every trusted clone, and again after changing the guard. They require Python 3.10+ and [Gitleaks 8.30.1](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1) on PATH. On Windows use `py -3` in place of `python3` if needed.

```sh
python3 -I -B .github/secret_guard.py install
python3 -I -B .github/secret_guard.py check
```

The installer copies the guard into the local Git hooks directory. It stops if it finds unrelated hooks or a custom hooks path. Git does not install hooks when you clone a repository. A new machine or a moved clone needs its own setup.

- **Before committing**, Git checks the staged tree and the commit message.
- **Before pushing**, Git checks outgoing commits, including intermediate snapshots, messages, tags and the final tree. This also catches a secret added and then deleted in separate commits. The first push of a new branch uses the reviewed baseline in the script. Use a full clone.
- **On GitHub**, push protection covers supported patterns. Actions checks pushes after upload and checks pull requests again. This is a warning layer. A failing workflow cannot undo a push.

Use environment variables or a secret manager. Keep real credentials out of examples, URLs, screenshots, archives and commit messages. An ignored file can still be tracked. The guard checks readable content and ZIP entries, with a 64 MiB file limit, 128 MiB scan budget and four archive levels. It cannot recognise every credential or read text in images.

If blocked, remove the value from all outgoing commits and stage the corrected files. If a key was published, revoke or rotate it immediately. Never paste the value into an issue or a log. For a false alarm, verify the field before proposing a narrow exception.
