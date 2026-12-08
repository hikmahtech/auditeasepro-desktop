# AuditEase Pro for Windows: installers

This repository holds the Windows installers of AuditEase Pro, the free one-person app for internal
auditors, and the scripts that test each build on a real Windows machine. The app's source code is
private and is not here.

## Download

Download the installer from the latest release:
https://github.com/hikmahtech/auditeasepro-desktop/releases/latest

It runs on Windows 10 and 11, 64-bit. You need a free licence key: get one at
https://www.auditeasepro.com/download. Each release lists its installer's size and SHA-256.

## First run

The installer is not code-signed yet, so Windows SmartScreen says "Windows protected your PC". Click
**More info**, then **Run anyway**.

You don't need admin rights. It installs for your user only.

## Licences

The test scripts in `smoke/` and `.github/` are published under the MIT licence.

The app includes third-party software, each under its own licence. The list and the licence texts
are in `THIRD-PARTY-NOTICES.txt`, which is installed next to the app and attached to each release:
https://github.com/hikmahtech/auditeasepro-desktop/releases/latest/download/THIRD-PARTY-NOTICES.txt
