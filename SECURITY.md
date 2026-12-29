# Security Policy

## Supported Versions

| Version | Supported          |
|---------|-------------------|
| 0.9.x   | ✅ Active         |
| 0.8.x   | ✅ Active         |
| < 0.8   | ❌ Not supported  |

## Reporting a Vulnerability

We take security vulnerabilities seriously. If you discover a security issue, please report it responsibly.

### How to Report

**Please DO NOT open a public GitHub Issue for security vulnerabilities.**

Instead, please use one of the following methods:

1. **Email**: Send details to the project maintainers privately
2. **Private Security Advisory**: Use GitHub's Security tab to report privately

### What to Include

Please include the following information in your report:

- **Description**: Clear description of the vulnerability
- **Impact**: What could an attacker do with this vulnerability?
- **Reproduction Steps**: Detailed steps to reproduce the issue
- **Environment**:
  - CoApis version
  - Docker version
  - OS version
  - Any relevant configuration

### Response Timeline

| Stage | Timeline |
|-------|----------|
| Acknowledgment | Within 48 hours |
| Initial Assessment | Within 1 week |
| Fix Development | Within 2-4 weeks (depending on severity) |
| Public Disclosure | After fix is released |

## Security Features

CoApis includes several built-in security features:

### Authentication & Authorization

- **JWT-based Authentication**: Secure token-based auth with configurable expiration
- **RBAC (Role-Based Access Control)**: Fine-grained permissions by role
- **Multi-tenant Isolation**: Complete data separation between users

### Data Protection

- **Path Traversal Prevention**: Built-in checks against `..` and absolute paths
- **File Permission Controls**: Sensitive files (auth.json, users.json) restricted to 600
- **Secret Management**: Provider credentials stored in isolated `.secret/` directory

### API Security

- **Rate Limiting**: Per-user request rate limits based on user level
- **Input Validation**: Pydantic v2 validation on all API endpoints
- **CORS Protection**: Configurable cross-origin resource sharing

### Audit & Compliance

- **Audit Logging**: All operations logged in JSONL format
- **Token Usage Tracking**: Per-user token consumption monitoring
- **Shell Command Whitelist**: Role-based command execution controls

## Security Best Practices

### Deployment

1. **Use strong JWT secrets**: Generate a random 256-bit key for `JWT_SECRET`
2. **Restrict port exposure**: Only expose necessary ports (4208 by default, or 443 behind a reverse proxy)
3. **Enable HTTPS**: Use a reverse proxy (Nginx) with TLS certificates
4. **Regular backups**: Backup `system/` and `workspaces/` directories regularly

### Configuration

1. **Enable authentication**: Set `COAPIS_AUTH_ENABLED=True`
2. **Set token quotas**: Configure per-user token limits to prevent abuse
3. **Use rate limiting**: Enable request rate limits based on user levels
4. **Restrict shell access**: Configure `shell_permissions` in `permissions.json`

### Monitoring

1. **Check audit logs**: Review `logs/audit.log` regularly
2. **Monitor token usage**: Track consumption via `/api/users/me`
3. **Watch for anomalies**: Alert on unusual request patterns

## Known Limitations

- Local deployment only — no built-in multi-node clustering
- SQLite backend — suitable for small to medium deployments
- No built-in encryption at rest (use disk-level encryption if needed)

## References

- [OWASP Top 10](https://owasp.org/www-project-top-ten/)
- [FastAPI Security](https://fastapi.tiangolo.com/tutorial/security/)
- [Docker Security Best Practices](https://docs.docker.com/build/building/best-practices/)

---

**Last updated**: 2026-05-27
