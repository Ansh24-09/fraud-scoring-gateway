# Put the gateway on a server

This guide sets up the gateway on one new Ubuntu server. You don't need to have done this before. Do the steps in order.

At the end:

- Callers reach `https://your-domain/v1/authorize`. Every other address gives a 404.
- The HTTPS certificate is created and renewed for you.
- You see the dashboards through a private SSH tunnel.

In the commands, replace these with your own values:

| Example | Your value |
|---|---|
| `fraud.example.com` | The domain name for the gateway |
| `203.0.113.7` | The server's public IP address |

"On your computer" means your laptop. "On the server" means after you logged in with `ssh`.

## 1. Get a server and a domain

You need:

- A server with Ubuntu 24.04, 4 CPUs and **8 GB of memory**. The memory limits of all services add up to about 6 GB. For 4 GB, see [Small servers](#small-servers).
- A domain name that you control.

## 2. Point the domain at the server (DNS)

Log in where you bought the domain. Add this record:

| Type | Name | Value |
|---|---|---|
| A | `fraud` | `203.0.113.7` |

If your server also has an IPv6 address, add an `AAAA` record with it. If not, make sure there is no `AAAA` record.

Check it, on your computer:

```bash
nslookup fraud.example.com
```

It must show your server's address. This can take from minutes to a few hours. Wait for it: the certificate in step 8 needs it.

## 3. Log in with an SSH key

An SSH key is safer than a password. On your computer, create one if you have none:

```bash
ssh-keygen -t ed25519
```

Choose a passphrase when it asks. Then copy the public half to the server:

```bash
ssh-copy-id root@203.0.113.7
ssh root@203.0.113.7
```

Now you are on the server. Create a normal user, so you don't work as `root`:

```bash
adduser deploy
usermod -aG sudo deploy
rsync --archive --chown=deploy:deploy ~/.ssh /home/deploy
```

**Keep this window open.** In a second window on your computer, check that the new user works:

```bash
ssh deploy@203.0.113.7
sudo whoami        # must print: root
```

Only then turn off password logins. On the server, as `deploy`:

```bash
printf 'PasswordAuthentication no\nPermitRootLogin no\n' | sudo tee /etc/ssh/sshd_config.d/00-keys-only.conf
sudo sshd -t && sudo systemctl restart ssh
```

Open a third window and check that `ssh deploy@203.0.113.7` still works. Then close the others. From now on, always log in as `deploy`.

## 4. Update the server and turn on the firewall

On the server:

```bash
sudo apt update && sudo apt upgrade -y
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
sudo ufw status
timedatectl        # must say: System clock synchronized: yes
```

The clock matters. The gateway refuses payments whose time is more than 5 minutes away from its own clock.

If your provider has its own firewall page, allow the same three ports there: 22, 80 and 443.

> **ufw does not protect Docker's ports.** Docker opens the ports it publishes itself, past ufw. That is why `docker-compose.prod.yml` publishes only 80 and 443 to the world. Never add a line such as `ports: ["5432:5432"]`. If you must publish a port for yourself, write `127.0.0.1:` in front of it.

## 5. Install Docker

These are the commands from [Docker's own guide](https://docs.docker.com/engine/install/ubuntu/). On the server:

```bash
sudo apt install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

sudo tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker deploy
```

Log out and in again, so that the last line takes effect. Then check:

```bash
docker run --rm hello-world
docker compose version      # must be 2.24.4 or newer
```

Anyone in the `docker` group has full control of the server. Add nobody else.

## 6. Get the code

On the server:

```bash
cd ~
git clone https://github.com/Ansh24-09/fraud-scoring-gateway.git
cd fraud-scoring-gateway
```

Run all later commands on the server in this directory.

## 7. Create a key and the settings file

Each caller needs its own API key. This creates one for a caller named `checkout`:

```bash
docker build -t gateway-tools .
docker run --rm gateway-tools python -m gateway.apikey checkout
```

It prints two things:

- **The key.** Give it to the caller, through a password manager or another safe way. You can't see it again. Don't save it on the server.
- **The entry**, such as `checkout:3f1c...`. It goes in the settings file below. It can't be turned back into the key.

Now create the settings file, `.env`. Change the domain and the entry before you run this:

```bash
(umask 077; cat > .env <<EOF
COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml:docker-compose.ops.yml
DOMAIN=fraud.example.com
API_KEYS=checkout:PASTE_THE_ENTRY_HERE
POSTGRES_PASSWORD=$(openssl rand -hex 32)
GF_SECURITY_ADMIN_PASSWORD=$(openssl rand -hex 32)
EOF
)
ls -l .env      # must start with: -rw-------
```

What the lines mean:

| Setting | Meaning |
|---|---|
| `COMPOSE_FILE` | Makes every `docker compose` command use the production files. Without it you would start the demo setup. |
| `DOMAIN` | Your domain, in lowercase, without `https://` |
| `API_KEYS` | The callers that may use the gateway, separated by commas |
| `GATEWAY_MODE` | Not in the file at first. Without it the gateway only watches. See [Watch first](#watch-first). |
| `POSTGRES_PASSWORD` | The database password. `openssl` made a random one. |
| `GF_SECURITY_ADMIN_PASSWORD` | The password of the Grafana user `admin` |

Rules for this file:

- Never commit it, email it or paste it in a chat.
- Save a copy in your password manager.
- Don't add `ALLOW_ANONYMOUS`. The gateway would refuse to start.
- Don't set `MAX_EVENT_AGE_S` to `off`. That would let fraudsters dodge the speed checks.

`docker-compose.ops.yml` adds saved data, backups and alerts. Read [operations.md](operations.md) for its settings before you start.

## 8. Start it

```bash
docker compose up -d --build --wait
```

The first start takes a few minutes. If a setting is missing or unsafe, it stops and names the setting. For the second kind, see the message with `docker compose logs preflight`.

Now watch Caddy, the web server in front, get the certificate:

```bash
docker compose logs caddy | grep -i certificate
```

Look for `certificate obtained successfully`. If you see errors instead, check the DNS record from step 2 and that ports 80 and 443 are open. Fix the cause before you try again and again: Let's Encrypt blocks a domain for a while after too many failures.

## 9. Check it

On the server:

```bash
docker compose ps
```

Every service must be `Up`, and `healthy` where it says so. `preflight` is not in the list, because it ends after its check.

On your computer, first type the key without showing it on the screen:

```bash
read -rs API_KEY       # paste the key, then press Enter
```

Send a test payment:

```bash
curl -i https://fraud.example.com/v1/authorize \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"txn_id":"test-'$(date +%s)'","card_id":"test-card","merchant_id":"test-shop","amount":42.5,
       "mcc":1,"country":"IN","card_country":"IN","channel":"pos","ts":'$(date +%s)'}'
```

You must see `200` and a `decision`. Then check that the private pages are closed:

```bash
for p in metrics healthz docs openapi.json admin/chaos; do
  curl -s -o /dev/null -w "$p %{http_code}\n" https://fraud.example.com/$p     # each must say 404
done
curl -sI http://fraud.example.com | head -2                                    # must say 308 and https://
for port in 3000 5432 6379 8000 9090 9093; do
  nc -z -w 3 fraud.example.com $port && echo "$port IS OPEN, stop and fix this"  # must print nothing
done
```

What callers can get back:

| Status | Meaning |
|---|---|
| 200 | A decision |
| 401 | The key is missing, wrong or sent twice |
| 404 | Wrong address or method. Only `POST /v1/authorize` exists, without a `?` or a `/` at the end. |
| 409 | The same payment is being decided right now |
| 413 | The body is over 4 KB. A normal one is under 1 KB. |
| 422 | A field is wrong, or the time is too old |
| 499, 502 | The body came too slowly, or the gateway is restarting |
| 503 | The gateway is busy. Wait as long as `Retry-After` says and send it again. |

Callers should send a payment again with the same `txn_id`. The gateway then doesn't count it twice.

## Watch first

The gateway starts in **watch mode**. It answers `APPROVE` to every payment and records what it would have decided. It doesn't stop anyone. Its model was trained on made-up payments, so nobody knows yet how well it works on yours.

**Tell whoever connects the payment system:**

- Only a `200` contains a decision. After anything else (`401`, `4xx`, `5xx`), and after no answer within 1 second, **let the payment go on as normal**. Otherwise a problem here would stop your sales.
- Don't act on `would_decide`. It is for your reports.
- Send a token as `card_id`, never a real card number. The gateway refuses what looks like one. If your tokens are only digits, some may be refused by mistake. Ask for help with `CARD_NUMBER_FIELDS` before you start.

**Every week or so, record what the payments turned out to be.** Make a file `outcomes.csv`. The times are when you learned it:

```
caller,txn_id,outcome,source,time
checkout,order-1001,legitimate,support,2027-01-20T10:00:00Z
checkout,order-1002,chargeback,bank,2027-02-03T09:30:00Z
```

`outcome` is `fraud`, `legitimate` or `chargeback`. Load the file, then see the results:

```bash
docker compose cp outcomes.csv gateway:/var/lib/gateway/outcomes.csv
docker compose exec gateway python -m gateway.outcomes /var/lib/gateway/outcomes.csv
docker compose exec gateway rm /var/lib/gateway/outcomes.csv
docker compose exec gateway python -m gateway.evaluate     # how much fraud it finds, and how many good customers it flags
docker compose exec gateway python -m gateway.drift        # how different your payments are from the training data
```

Chargebacks can take months, so early numbers look better than they are. The report warns about that and about small numbers.

**Before you let it block payments,** all of this must be true:

1. The model was trained again on your own payments.
2. `gateway.evaluate` shows good results over several months, with at least a few hundred confirmed frauds.
3. You decided how many good customers you accept to lose.
4. You decided what happens when Redis is down. The simple rules that take over then can approve a risky payment of 9,999.
5. Your payment provider agreed, and you know which security rules (PCI DSS) apply to you.

Then set `GATEWAY_MODE=enforce` in `.env` and run `docker compose up -d --wait`. To go back, remove the line and run the command again.

## 10. See the dashboards

Grafana is not on the internet. Open a tunnel, on your computer:

```bash
ssh -L 3000:localhost:3000 deploy@fraud.example.com
```

Leave it open and go to <http://localhost:3000>. Log in as `admin` with the `GF_SECURITY_ADMIN_PASSWORD` from `.env`. If your computer already uses port 3000, write `-L 3001:localhost:3000` and open port 3001.

To check the gateway itself, on the server:

```bash
docker compose exec gateway python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/healthz').read().decode())"
```

## Update to a new version

Callers get errors for some seconds during an update. Pick a quiet moment.

```bash
git rev-parse HEAD | tee ~/last-good-version      # remember the version that works
git pull
docker compose run --rm --no-deps caddy caddy validate --config /etc/caddy/Caddyfile
docker compose up -d --build --wait
docker compose restart caddy prometheus           # they read their settings files only when they start
```

Then do the checks in step 9 again. `docker image prune -f` frees the space of old versions.

Also run `sudo apt update && sudo apt upgrade` every month. Restart the server with `sudo reboot` if it asks. The gateway starts again by itself.

## Go back to the last version

```bash
git checkout "$(cat ~/last-good-version)"
docker compose up -d --build --wait
docker compose restart caddy prometheus
```

Your data stays. Read the release notes first if the new version changed the database: an older version may not be able to write to it. Payments are still answered then, and the records wait in a file on disk.

To return to the newest version later, run `git checkout main` and update as usual.

## Change a caller's key

Do this once a year, and at once if a key may have leaked. The caller doesn't have to stop.

1. Create a second key with the **same name**, as in step 7.
2. Open the settings with `nano .env`. Add the new entry after the old one, with a comma and no space: `API_KEYS=checkout:OLD,checkout:NEW`
3. Run `docker compose up -d --wait`. Both keys work now.
4. Give the new key to the caller. Wait until they use it.
5. Remove the old entry from `.env` and run `docker compose up -d --wait` again. The old key now gets a 401.

If the key leaked, skip the waiting: remove the old entry right away.

To add another caller, create a key with a new name and add its entry in the same way.

## Change the other passwords

**Database.** Changing `.env` alone is not enough, because the database keeps its own copy. Create a password with `openssl rand -hex 32`. Then:

```bash
docker compose exec postgres psql -U fraud -c '\password fraud'     # type the new password twice
nano .env                                                          # the same password in POSTGRES_PASSWORD
docker compose up -d --wait
```

**Grafana.** Change it in Grafana, under your profile. Then put the same password in `.env`, so that you find it again.

## When something is wrong

| What you see | What to do |
|---|---|
| `set ... in .env` | That setting is missing. See step 7. |
| `preflight ... didn't complete successfully` | `docker compose logs preflight` names the unsafe setting. |
| `gateway is unhealthy` | `docker compose logs --tail 50 gateway`. Often a bad `API_KEYS` entry or a wrong database password. |
| The browser warns about the certificate | `docker compose logs caddy`, then check step 2. |
| 502 for longer than a minute | `docker compose ps`, then the logs of the gateway. |

To stop everything, run `docker compose down`. Your data stays.

**Never run `docker compose down -v`.** The `-v` deletes the database, the records and the certificates.

## What the logs contain

Caddy logs the time, IP address, path and status of each request. It never logs keys, other headers, bodies or the part after a `?`. Each service keeps at most 50 MB of logs.

## Small servers

The memory limits add up to about 6 GB: 1.6 GB for Caddy, the gateway, Prometheus and Grafana, and 4.4 GB for the database, Redis, backups and alerts. In a quiet system they use far less, about 0.5 GB. But if everything grew to its limit, a 4 GB server would run out and Linux would kill a service.

On 4 GB, add these lines to `.env`:

```bash
REDIS_MAXMEMORY=256mb
IDEMPOTENCY_REDIS_MAXMEMORY=256mb
REDIS_MEM_LIMIT=768m
IDEMPOTENCY_REDIS_MEM_LIMIT=768m
POSTGRES_MEM_LIMIT=512m
```

The limits then add up to about 4.4 GB, still a little over. Watch the memory with `docker stats`, and move to 8 GB when traffic grows. A full Redis doesn't stop the gateway, but its decisions get worse.

## For developers

`python3 deploy/caddy/verify.py` starts this setup on your own machine with throwaway secrets, checks everything above from the outside, and removes it again. Run it after any change to `docker-compose.prod.yml` or `deploy/caddy/Caddyfile`.
