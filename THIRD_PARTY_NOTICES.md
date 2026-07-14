# Third-party software

`vendor/sony-head-tracker/` contains the Windows x64 release and documentation of
[Sony Head Tracker](https://github.com/NicholasSlattery/sony-head-tracker),
version 2.2.0, licensed under the MIT License. Its upstream `LICENSE`, `README.md`,
`CHANGELOG.md`, and `PROTOCOL.md` are included beside the executable.

The current application does not execute this program. It remains only as an
auditable record of the earlier hardware investigation and is not a runtime
dependency.

- Release: <https://github.com/NicholasSlattery/sony-head-tracker/releases/tag/v2.2.0>
- Release ZIP SHA-256: `ff75f6b2bae17535c6ac8a2860129ee2b27e710972423efd64655f9d2488598e`
- Extracted EXE SHA-256: `1a6c308e2c02f1039d837311eba81d1f562d0b60ec66e6f71e1b7933f2e46a55`

The release ZIP hash was checked against the upstream `SHA256SUMS.txt` before
extraction on 2026-07-14.

Live HID access is provided by the separately installed
[cython-hidapi](https://github.com/trezor/cython-hidapi) package, pinned to
version 0.15.0 in `requirements.txt`. It includes the BSD-licensed HIDAPI
implementation and is installed into the local virtual environment rather than
vendored into this repository.
