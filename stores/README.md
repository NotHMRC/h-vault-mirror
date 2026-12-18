# App-store listings

Ready-made listings for home-server systems. They all use the published image `ghcr.io/nothmrc/h-vault-mirror`
(built for amd64, arm64 and 32-bit ARM by `.github/workflows/image.yml`), and keep everything in one data folder.

| System  | Files                    | How to submit                                                                        |
|---------|--------------------------|--------------------------------------------------------------------------------------|
| CasaOS  | `casaos/docker-compose.yml` | Pull request to https://github.com/IceWhaleTech/CasaOS-AppStore (folder `Apps/h-vault-mirror`), or "Custom install" → import this file |
| Umbrel  | `umbrel/h-vault-mirror/` | Pull request to https://github.com/getumbrel/umbrel-apps, or a community app store repo |
| Runtipi | `runtipi/h-vault-mirror/` | Pull request to https://github.com/runtipi/runtipi-appstore (folder `apps/h-vault-mirror`) |
| Unraid  | `unraid/h-vault-mirror.xml` | Add the template URL in Community Applications, or a pull request to a template repo |

The mirror uses host networking: the setup page is on port 8450, and a public mirror with its own domain also needs
ports 80 and 443. Most of these systems already use 80/443 for their own dashboard, so the **free address** option
(a Cloudflare Tunnel, no ports at all) is the one to pick there; it's the default.
