# Security

## Reporting a vulnerability

Please report it in private, and not in an issue or a pull request: on the page of this repository
choose **Security**, then **Report a vulnerability**. Only the maintainers see what you write there.
If that button is missing, open an issue that asks for a private way to report and says nothing about
the fault.

It helps to have:

- the version or commit, and how it is deployed;
- the steps, or a request that shows it;
- what somebody could do with it.

Leave out the data of real people. Try it only on an installation of your own: the service sends mail,
and an account or a link that is not yours belongs to a reader.

This is a small project without a promised time to answer. You will be told whether the report was
understood, and when a fix is out. Please keep the details to yourself until then.

## Which versions get fixes

| Version | Fixes |
| --- | --- |
| 4.x | On `main`, and in the next release |
| 3 (`v3-final`) and older | None |

## If you run the service

- The operators of an installation answer for it, not this project. Its readers find a contact in the
  footer of each page (`SUPPORT_EMAIL`).
- After a leak of a key or a password: [secret-rotation.md](docs/operations/runbooks/secret-rotation.md).
- What is stored about readers, and for how long: [privacy.md](docs/privacy.md).
- Before the first reader: [go-live.md](docs/operations/go-live.md). Its lines on network policies, the
  access log and trusted proxies are part of the protection.
- The images of a release are signed, and a list of their contents is attached to them. Check them with
  `cosign verify` before they are installed.
