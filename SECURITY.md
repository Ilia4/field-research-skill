# Security

- Review `SKILL.md`, `install.sh` and `scripts/fr.py` before installation from an untrusted fork.
- Never commit service-account JSON, API keys, Telegram tokens, cookies, SQLite databases or exports.
- The installer does not modify agent credentials, channels, approval policy or system services.
- Research data is stored outside the skill directory and is preserved during updates and normal uninstall.
- Web reads reject loopback, private and reserved destinations after DNS resolution and after redirects.
- CAPTCHA, authentication and access controls must not be bypassed.

Report vulnerabilities privately to the repository owner before publishing details.
