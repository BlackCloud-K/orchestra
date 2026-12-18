# Changelog

## 0.1.0b1 - first public beta

The first public release. Windows 11 only.

### Highlights

- Claude Code, Codex and Antigravity (`agy`) can ask each other for help from their own native
  sessions. The receiving vendor works with its own tools.
- Requests can return an id at once; pick up the result later, cancel, or continue the same
  native session with a follow-up.
- `orchestra models` and `orchestra quota` show the models you can ask, per-vendor defaults and
  quota windows, including the reset time when the vendor reports it.
- Optional Console group chat in the browser (`orchestra chat`): members from all three vendors,
  recipient order, quoting, stop, adding a message to a running turn, and a view of delegations.
- `orchestra setup` previews first, writes only with `--apply`, and can remove what it wrote
  with `--uninstall --apply`.
- A local, single-user personal service on loopback (`orchestra service start`).

### Upgrade notes

- The Console is on by default. A configuration that already sets `console.enabled: false` keeps
  the Console off. Remove the line or set it to `true` to turn it on.
- The Console login cookie name now includes the service port. After upgrading from an earlier
  development build you need to sign in to the Console once more. `orchestra chat` signs you in
  automatically.

### Known limits

See "Status and known limits" in the README.
