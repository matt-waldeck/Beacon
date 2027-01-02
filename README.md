# Beacon

A simple, good-looking monitoring dashboard for homelabs. Beacon reads your UniFi gear from the controller's API (or logs in to it over SSH), pings your servers, and shows it all on tiles you arrange yourself, with graphs, lists and a launcher for your apps. It runs in one small Docker container and needs no database server.

## Features

- **Network:** CPU, memory, load, uptime, throughput and wireless clients (with a 2.4 / 5 / 6 GHz split and PoE draw for devices checked over SSH) from UniFi devices, in a sortable list with graphs for each device.
- **Servers:** ping time and up/down status, marked as a server or a virtual machine.
- **Apps:** a launcher with icons looked up for you from selfh.st (or Dashboard Icons, your choice).
- **Home and tiles:** drag, resize and add tiles for anything Beacon tracks, with a choice of hover effects.
- **Looks:** Honeycrisp (glass), Pastel and Stark themes, your own name, logo and favicon.
- **Backup:** automatic snapshots on the server and copies on a network share (SMB, FTP or FTPS), each with its own schedule and retention, to download or restore from a list (Settings > Backup).
- **People:** several users (admin, user, viewer), each account with its own Home layout and look, an optional view-only guest profile, inactivity sign-out.

## Quick start

1. Copy `.env.example` to `.env`. Set `SSH_USER` and `SSH_PASSWORD`, the login your devices share, and `TZ` to your time zone if you want the nightly device check at your 1am rather than UTC's. To read your devices from the UniFi Network application instead of over SSH, add it under Settings > UniFi once Beacon is running (see [UniFi API](#unifi-api)).
2. `docker compose up -d --build`
3. Open `http://<server>:8080`. On first start Beacon shows a setup page where you create the admin account with a name, email and password. Do this right after starting it, before anyone else on your network can reach the page; to skip the page, set `UI_PASSWORD` in `.env`.
4. Add devices and servers from the Network and Servers tabs.

Your data lives in `./data`. Back that folder up. History is kept for 7 days by default (Settings > Monitoring changes that, up to a year); Settings > About shows how much space it takes and can clear the icon cache or delete history. Every settings file keeps a `.bak` copy and a damaged one is restored automatically.

## Settings you can put in `.env`

| Setting | What it does |
| --- | --- |
| `SSH_USER`, `SSH_PASSWORD`, `SSH_KEY_FILE`, `SSH_PORT` | Shared SSH login for all devices |
| `TZ` | Time zone, which sets what "1am" means for the daily device check (default UTC) |
| `UNIFI_URL`, `UNIFI_API_KEY`, `UNIFI_SITE`, `UNIFI_VERIFY_TLS` | Optional: one UniFi site from the environment instead of Settings > UniFi; see [UniFi API](#unifi-api) |
| `UI_USER`, `UI_PASSWORD` | Admin name and password. When set, the setup page is skipped and the password is applied at every start (also how you get back in) |
| `UI_AUTH=off` | No sign-in at all. Only if your reverse proxy handles it |
| `TRUST_PROXY=1`, `COOKIE_SECURE=1`, `BIND_ADDR=127.0.0.1` | Behind a reverse proxy: real client addresses, HTTPS cookies, loopback-only port |
| `SELFHST_ICONS_SOURCE`, `DASHBOARD_ICONS_SOURCE` | Icon collections, for your own mirrors |

## Your account

Click your name at the top right for **Profile…**, **Change password…** and **Sign out**. In your profile you can set a **display name** and an **email address**, and upload a **picture**. Your account name is what you sign in with and doesn't change; the display name is what Beacon shows for you. Pictures are cut to a 256-pixel square in your browser before they are uploaded, and only you (and admins) can see them.

Accounts that sign in through single sign-on (below) get their display name, email and picture from the identity provider every time they sign in, and those can't be changed in Beacon. Their password is managed at the provider too, so they have no Change password item.

## Notifications

Settings > Notifications sends a message when something stops answering and another when it answers again. Tick what you want to hear about (network devices, servers and VMs, UniFi controllers), then choose **Configure…** to add as many destinations as you like, each set up on its own:

- **Webhook:** a generic JSON message, or one shaped for Discord, Slack or ntfy.
- **Email:** through your own mail server (host, port, STARTTLS, SSL/TLS or none, an optional login). Beacon doesn't deliver mail itself, it hands it to a server such as your ISP's, a mail service or one on your network.

**Test** on each destination sends one message using what is filled in, saved or not. Every message goes to every destination that is switched on.

A message goes out after a device has failed a few checks in a row (3 by default, 1 to 20), so one missed check stays quiet, and the recovery message says how long it was down. If a UniFi controller is unreachable you get one message about the controller, not one for each of its devices. **Combine many messages into one** is off by default: switch it on and choose a number, and when at least that many messages arrive together (within 15 seconds of each other) they are sent as a single message listing everything, which keeps a network outage from sending dozens. With it on, every message waits up to 15 seconds so that others can join it; fewer than the number go out separately after that wait.

Webhook addresses and mail passwords are kept on the server and never sent back to the page. If a message can't be sent, the page says why on that destination's card.

## Single sign-on

Settings > Single sign-on lets people sign in with your organization's identity provider instead of a Beacon password. It uses OpenID Connect, so it works with **Microsoft 365 (Entra ID)**, **Okta**, **Keycloak**, **Authentik** and any other provider that has an OpenID Connect discovery document. Each provider you switch on adds a "Sign in with…" button under the password form. SAML isn't supported.

To add one, choose **Configure…**, pick the provider, and register the **redirect address** shown for it (`https://your-beacon/api/sso/<id>/callback`) at the provider, which also gives you the client ID and secret. Set **Beacon's address** on the same page to the address people use in their browser (the one behind your reverse proxy); the redirect addresses are built from it. **Test** checks that Beacon can reach the provider, and one real sign-in checks the client ID and secret.

- **Accounts:** the first time someone signs in, Beacon creates an account for them with no password. Their display name, email and picture are filled in from the provider at every sign-in and can't be edited in Beacon (see Your account). It is kept apart from the accounts you create under Users, even when the name or email matches, so signing in through a provider can never take over one of those. Delete the account under Users to remove it (and to cut off a session straight away).
- **Roles:** set again at every sign-in. Someone with one of the **admin values** (a role, or group, in the claim you choose) is an admin; everyone else gets the default role (viewer or user). **Only allow** limits sign-in to people with one of those values, and **Email domains** limits it by address. Who may sign in at all is best controlled at the provider (Microsoft's "Assignment required", an Authentik policy, and so on); these are an extra check. There always has to be an admin with a password, and accounts from a provider don't count.
- **Microsoft 365:** enter your tenant ID or domain; `common`, `organizations` and `consumers` aren't accepted, because they would let in people from any organization. Beacon uses the v2.0 endpoint. The simplest way to give roles is to add **app roles** (such as `Beacon.Admin`) to the app registration, assign people or groups to them under Enterprise applications, and enter the role's value as an admin value (the claim is `roles`). Groups work too (claim `groups`, with group IDs); for people in too many groups for the token, Beacon asks Microsoft Graph for the list, which is why it then also asks for the `User.Read` permission. Microsoft's email claim is optional, so Beacon falls back on the sign-in name. Beacon also asks for Microsoft Graph's `User.Read` permission (the default one for a new app registration) to fetch the profile photo, which isn't in the token. Client secrets expire (at most after 24 months), so note the date.
- **Okta, Keycloak, Authentik:** use the issuer URL (`https://dev-123456.okta.com`, `https://keycloak.example.com/realms/home`, `https://authentik.example.com/application/o/beacon/`). The role claim is `groups` unless you change it; Keycloak's realm roles are `realm_access.roles`. Okta needs `groups` in **Extra scopes**. Authentik tokens signed with the client secret (when no signing key is chosen) are accepted.

Pictures come from the `picture` claim (Okta, Keycloak, Authentik) or from Microsoft Graph. Beacon only downloads one from the provider's own address or from an https address on the public internet, never follows a redirect, and keeps only PNG, JPEG or WebP under 400 KB, because a person can often set their own picture address at the provider. Sign-in uses the authorization code flow with PKCE. Beacon checks the ID token's signature, issuer, audience, expiry and nonce, and the sign-in has to finish in the same browser that started it. A failed sign-in returns to the sign-in screen with the reason. Beacon doesn't sign people out of the provider, or check with it again during a session: the usual inactivity timeout applies. This needs PyJWT, which is in `requirements.txt`, so rebuild the image after updating.

## UniFi API

Open Settings > UniFi, choose **Configure…** and add each UniFi Network application: a name, its address (for example `https://192.168.1.10:8443`), an API key (create one in the application under Settings > Control Plane > Integrations), and the site if it isn't `default`. **Test** tries the settings without saving. Beacon then asks each controller for every device's CPU, memory, load, uptime, throughput and wireless client count, instead of opening an SSH session to every device. It uses the official Network API, so you need a recent Network application. The page lists every site with a glowing status light, the controller type and version, when Beacon last heard from it, and how many devices it has.

- **Matching:** controller devices are matched to the devices in your list by IP address, and when several sites know the same device the first one in the list wins. Anything no site knows (a non-UniFi host, say) is still checked over SSH. If a controller is unreachable, the devices it answered for last time show the error while the rest carry on.
- **New devices:** **Check for new devices now** adds every controller device that isn't in your list yet and shows what it added in a small popup. Beacon does the same automatically, by default daily at 1am (server time, set with `TZ`). Configure… lets you turn that off or choose a time of day or an interval of hours. A device you remove from the list by hand is not added again until you add it back yourself or use "Forget devices removed by hand" in Configure….
- **Several sites:** with two or more sites, the Network tab gets a Site column and a site filter above the list. The filter also narrows the overview above it.
- **Throughput** is the device's uplink rate, not the sum of all its ports, so for a switch it is the traffic going up to the rest of the network. Some devices don't report one. **Wireless clients** are counted per access point. The Network overview shows devices online, wireless clients and total throughput.
- **Controller type** (UniFi OS console or standalone Network application) is worked out from which API address answered; the API doesn't report it.
- **PoE draw and the 2.4 / 5 / 6 GHz split are not in the UniFi API**, so Beacon only has them for devices it checks over SSH.
- **TLS:** controllers use a self-signed certificate by default, so the certificate isn't checked unless you tick "Check the certificate" for that site.
- `UNIFI_URL` and `UNIFI_API_KEY` (with optional `UNIFI_SITE` and `UNIFI_VERIFY_TLS`) still work and appear as one more site, named Environment, that can't be edited in Settings.

## Security notes

- Sign-in uses a session cookie; by default five wrong passwords lock that address out for five minutes (Settings > Security changes the number, 1 to 20). Keep Beacon behind HTTPS if it is reachable from outside your network.
- Guest access is off by default and is view-only.
- SSH host keys are pinned on first use: the first time Beacon connects to a device it remembers that device's key (in `./data/known_hosts`), and after that it refuses to connect if the key changes, so the shared password is never sent to an impostor. The first connection is trusted, so add devices on a network you trust. If you reset or replace a device, use Settings > Security > Forget SSH host keys to choose which devices to trust again.
- The container starts as root only to make `./data` writable, then runs Beacon as an unprivileged user (ID 10001).
- Changing a password has the same limit on wrong guesses, counted per person.
- The shared SSH password, the UniFi API keys, the single sign-on client secrets, the webhook address and the mail password never leave the server, except in a backup that an administrator downloads (see Backup). The sites' API keys are kept in `./data/unifi.json`, the notification settings in `./data/notify.json` and the single sign-on settings in `./data/sso.json`: readable only by Beacon, but not encrypted.

## Backup and restore

Settings > Backup (administrators) holds everything about backups. **Manage backups…** opens a window listing every backup, on this server or on a network share, each with its date, type (Automatic, Manual or Before a restore), size and what is in it, and lets you **download**, **restore** or **delete** it. Restoring shows what is inside and asks you to confirm first.

A backup is one `.zip` of your settings: network devices and servers (including how each device was added), the Apps layout and uploaded pictures, accounts, UniFi sites, notifications, single sign-on, branding, the backup settings themselves and pinned SSH keys. It does not include the history (monitoring starts collecting again), the icon cache or the session key.

**Automatic backups on this server** are on by default: every other Sunday at 03:00, kept for 1 year, saved in `/data/backups`. The first one is made at the first scheduled time. **Backups to a network share** are off until you set them up: every Sunday at 03:30, kept forever. Each has its own schedule (day, 2 weeks, week or month, at a time of your choosing, in the server's time zone) and its own retention (keep forever, keep for N days, weeks, months or years, or keep only the latest N). Retention only ever removes automatic backups, never one you made by hand or the copy made before a restore, and it always keeps the newest one. If a backup fails Beacon tries again half an hour later and shows the reason on the page.

Network shares can be **SMB** (Windows, Samba, most NAS devices), **FTP** or **FTPS** (FTP over TLS; untick "Check the server's certificate" for a self-signed one). Use **Test connection** before saving. Use a separate folder for each Beacon. Backups are sent under a temporary name and renamed when complete. Local snapshots are lost with the server, so the share is what to rebuild from: set up a fresh install, create the first administrator, point it at the share in Settings > Backup, then restore from the list.

Restoring first saves the current settings in `/data/backups` (the latest five are kept) and replaces accounts too, so you may need to sign in again with an account from the backup. A restore never switches the network backups back on by itself (it keeps the share's details); turn them on again once you have checked them.

A backup contains password hashes, API keys and mail, webhook and share passwords, so keep it private.

## Updating

Replace the files (including the new `entrypoint.sh`) and run `docker compose up -d --build`. Settings > About shows the version. When upgrading from an earlier version, each device's SSH host key is remembered the first time it is polled after the update, and the files in `./data` are handed to the unprivileged user automatically.

## Tests

`tests/` has the checks used before each release. `python3 tests/storage_test.py`, `tests/setup_test.py`, `tests/hostkey_test.py`, `tests/unifi_test.py` (a fake controller on localhost), `tests/notify_test.py` (a fake webhook receiver and mail server on localhost) and `tests/sso_test.py` (a fake identity provider that signs real tokens) and `tests/access_test.py` (who can reach every route, malformed requests, private files) and `tests/profile_test.py` (display names, email and pictures) need only Flask (and PyJWT, which is in `requirements.txt`) and run against a throwaway database with no real devices. `tests/ui_smoke.py`, `tests/ui_storage.py`, `tests/ui_notify.py`, `tests/ui_sso.py` and `tests/ui_profile.py` drive a real browser through a simulated Beacon and need Playwright with Chromium (`pip install playwright && playwright install chromium`).

## Icons

App icons are looked up by name in the [selfh.st icon collection](https://selfh.st/icons) by default, or in [Dashboard Icons](https://github.com/homarr-labs/dashboard-icons) if you pick it under Settings > About. They are fetched on demand and cached in `./data/icons`; Beacon does not bundle or redistribute them, and switching source clears the cache.

- selfh.st icons are licensed [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/): credit to selfh.st is given here and in Settings > About.
- Dashboard Icons is Apache-2.0.
- In both, the logos themselves are trademarks of their respective owners and are shown only to identify the apps.
