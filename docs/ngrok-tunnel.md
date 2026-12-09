# Reach Tally from Frappe Cloud with ngrok

ERPNext on Frappe Cloud cannot reach a TallyPrime that runs on a computer in your office. This guide puts an [ngrok](https://ngrok.com) tunnel on the Tally computer, which gives Tally's gateway a fixed HTTPS address protected by a username and password.

The tunnel connects outwards only. Nothing is opened on your office firewall or router.

At the end you will have:

- A fixed address, such as `https://tally-sync.ngrok-free.app`
- A username and password in front of it, since Tally's gateway has no login of its own
- A Windows service that starts the tunnel after a reboot, with nobody signed in

## Before you start

- Administrator access to the computer that runs TallyPrime, and internet access from it.
- Tally's gateway switched on: **F1 (Help) > Settings > Connectivity > Client/Server configuration**, with **TallyPrime acts as** set to **Server** or **Both**, and port **9000**. Restart TallyPrime after changing it.

## 1. Create an ngrok account

Sign up at [dashboard.ngrok.com/signup](https://dashboard.ngrok.com/signup). Open **Your Authtoken** and copy the token. Keep it private: it works like a password.

## 2. Install ngrok

In PowerShell, run as Administrator:

```powershell
winget install ngrok.ngrok
ngrok config add-authtoken <YOUR_AUTHTOKEN>
```

Without `winget`, use the installer from [ngrok.com/download](https://ngrok.com/download).

## 3. Reserve a domain

In the ngrok dashboard, open **Domains** and create one. The free plan includes one static domain, for example `tally-sync.ngrok-free.app`. It stays the same across restarts.

## 4. Write the configuration

Create `C:\ngrok\ngrok.yml`, and replace the authtoken, the domain and the password:

```yaml
version: "3"
agent:
  authtoken: YOUR_AUTHTOKEN
endpoints:
  - name: tally-sync
    url: https://tally-sync.ngrok-free.app
    upstream:
      url: 9000
    traffic_policy:
      on_http_request:
        - actions:
            - type: basic-auth
              config:
                realm: "tally"
                credentials:
                  - "erp_sync:CHOOSE_A_STRONG_PASSWORD"
```

Use a long, randomly generated password.

## 5. Test it by hand

Start the tunnel:

```powershell
ngrok start --all --config "C:\ngrok\ngrok.yml"
```

From a second window or another computer:

```powershell
curl -u erp_sync:CHOOSE_A_STRONG_PASSWORD https://tally-sync.ngrok-free.app
curl https://tally-sync.ngrok-free.app
```

The first should get an answer from Tally. An XML error is fine: it means the request arrived. The second should get **401 Unauthorized**, which shows the password is required. Then stop the tunnel with `Ctrl+C`.

## 6. Run it as a Windows service

In PowerShell, run as Administrator:

```powershell
ngrok service install --config "C:\ngrok\ngrok.yml"
ngrok service start
Get-Service ngrok | Select-Object Status, StartType
```

Status should be **Running** and StartType **Automatic**. If it is not Automatic:

```powershell
Set-Service -Name ngrok -StartupType Automatic
```

## 7. Check that it survives a reboot

Restart the Tally computer and do not sign in to it. From another computer, run `curl https://tally-sync.ngrok-free.app`. A **401** means the tunnel came back on its own.

> [!IMPORTANT]
> The tunnel starts by itself, but TallyPrime does not. After a reboot, someone has to sign in, open TallyPrime and load the company before ERPNext can sync. Until then the connector reports Tally as unreachable and retries.

## 8. Connect ERPNext

In ERPNext, open **Tally Connector > Tally Settings**:

| Field | Value |
| --- | --- |
| Tally Base URL | `https://tally-sync.ngrok-free.app`, with no path |
| Request Timeout (sec) | 45 to 60 |
| Auth Type | Basic Auth |
| Username, Password | The credentials from `ngrok.yml` |

Save, then click **Test Connection**. Tally Settings refuses a public address without HTTPS.

## Plans and limits

The free plan's request and data allowances are enough to start with. A busy site can outgrow them, and a request over the limit fails until the next period, so check [ngrok's pricing](https://ngrok.com/pricing) once you are syncing every day.
