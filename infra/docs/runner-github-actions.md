# Despliegue automático a OCI por rama (GitHub Actions + runner en la VM)

Flujo:

| Rama | Se despliega en | Workflow |
|---|---|---|
| `feature/*` → PR a `develop` | (solo CI) | `deploy-oci-dev.yml` job `ci` (nucleo-erp) / `ci.yml` (lazzar-erp) |
| push a `develop` (merge del PR) | VM de **DEV** | `deploy-oci-dev.yml` |
| `develop` → PR a `main` / `master`, merge | VM de **PROD** | `deploy-oci-prod.yml` |

Vercel y Supabase no cambian: `vercel.yml` y la integración de Git de Vercel siguen como están.
Un push a `develop` solo crea un *preview* en Vercel.

## Cómo funciona

La VM no tiene IP pública, así que GitHub no puede entrar a ella. En su lugar, la VM corre un
**runner self-hosted** de GitHub Actions: un servicio que abre una conexión **saliente** a
github.com (por el NAT de la VCN) y espera trabajos. No se abre ningún puerto.

El runner corre como un usuario sin privilegios, `github-runner`, que **solo** puede ejecutar:

```
sudo -n /usr/local/sbin/erp-deploy api   # nucleo-erp
sudo -n /usr/local/sbin/erp-deploy web   # lazzar-erp
```

`erp-deploy` (en este repo: `infra/deploy/erp-deploy`) lee la rama de `/etc/erp/deploy.conf`,
y como `ubuntu` (dueño de los checkouts, sus llaves de despliegue y sus `.env`):

- **api**: `git fetch` + `checkout -B <rama> origin/<rama>`, `.venv/bin/pip install -r requirements.txt`,
  `manage.py migrate --noinput`, `collectstatic --noinput`, luego `systemctl restart erp-api`
  y espera hasta 60 s a que `http://127.0.0.1:8000/healthz/` responda.
- **web**: lo mismo con `npm ci` + `npm run build`, `systemctl restart erp-web` y `curl -I http://127.0.0.1:3000/`.

Los `.env` no se tocan (`git checkout -f` no borra archivos no versionados; no se usa `git clean`).
Si un paso falla, el servicio **no** se reinicia y el job queda en rojo.

Por qué así y no "sudo systemctl restart" en el sudoers: el runner no puede leer `.env`, ni las
llaves de GitHub de `ubuntu`, ni elegir rama o comando. Si alguien lograra ejecutar código en el
runner, lo más que puede hacer es volver a desplegar la cabeza de la rama configurada.

## Antes de empezar

- El PR que agrega estos archivos ya está mergeado en `develop` de nucleo-erp.
- Eres **admin** del repo para registrar su runner (Settings → Actions → Runners). En
  `LuisChavezz/lazzar-erp` eso lo tiene que hacer su dueño, o darte rol admin.
- Tienes el túnel por Bastion. Desde **PowerShell** en Windows:

  1. OCI Console → Identity & Security → Bastion → `bastionerpdev` → *Create session* →
     **Port forwarding session**, IP `10.0.2.22`, puerto `22`, tu llave pública.
  2. En la sesión: ⋮ → *Copy SSH command*. Pégalo en una ventana de PowerShell, cambia
     `<privateKey>` por tu llave y `<localPort>` por `2222`. Se ve así (déjala abierta):

     ```powershell
     cd $HOME\.ssh
     ssh -i .\ssh-key-2026-12-09.key -N -L 2222:10.0.2.22:22 -p 22 ocid1.bastionsession.oc1...@host.bastion.mx-monterrey-1.oci.oraclecloud.com
     ```

  3. En **otra** ventana de PowerShell:

     ```powershell
     cd $HOME\.ssh
     ssh -i .\ssh-key-2026-12-09.key -p 2222 ubuntu@localhost
     ```

Todo lo que sigue se corre en la VM, como `ubuntu`.

## 1. Pasar los checkouts de la VM a `develop`

```bash
cd /srv/erp/nucleo-erp
git fetch origin '+refs/heads/develop:refs/remotes/origin/develop'
git checkout -B develop origin/develop
ls infra/deploy/          # erp-deploy, deploy.conf.example, sudoers-github-runner, lazzar-erp/

# Confirma que npm se encuentra con el PATH de sudo (si sale vacío, Node se instaló con nvm: avísame)
sudo -u ubuntu -H bash -c 'command -v npm node'
```

## 2. Usuario del runner y permisos

```bash
# Usuario sin sudo general y sin contraseña
sudo adduser --system --group --shell /bin/bash --home /home/github-runner github-runner

# Que no pueda leer los secretos ni el home de ubuntu
sudo chmod 750 /home/ubuntu
sudo chmod 600 /srv/erp/nucleo-erp/.env
sudo chmod 600 /srv/erp/lazzar-erp/.env.production.local
ls -l /srv/erp/nucleo-erp/.env /srv/erp/lazzar-erp/.env.production.local   # -rw------- ubuntu ubuntu
```

Si `/srv/erp` o los repos son legibles por todos (`ls -ld /srv/erp /srv/erp/*`), está bien: el
código es público. Lo que importa son los `.env` y `/home/ubuntu/.ssh`.

## 3. Instalar el script, su configuración y el sudoers

```bash
cd /srv/erp/nucleo-erp
sudo install -o root -g root -m 0755 infra/deploy/erp-deploy /usr/local/sbin/erp-deploy

sudo mkdir -p /etc/erp
sudo install -o root -g root -m 0644 infra/deploy/deploy.conf.example /etc/erp/deploy.conf
cat /etc/erp/deploy.conf      # en DEV: API_BRANCH=develop y WEB_BRANCH=develop

sudo install -o root -g root -m 0440 infra/deploy/sudoers-github-runner /etc/sudoers.d/github-runner
sudo visudo -cf /etc/sudoers.d/github-runner     # debe decir "parsed OK"
```

Prueba el script **como lo hará el runner** (despliega develop de verdad):

```bash
sudo -u github-runner sudo -n /usr/local/sbin/erp-deploy api
sudo -u github-runner sudo -n /usr/local/sbin/erp-deploy web
# y comprueba que nada más está permitido (debe pedir contraseña / fallar):
sudo -u github-runner sudo -n systemctl restart erp-api ; echo "exit=$?"
```

Si el restart avisa `The unit file ... changed on disk. Run 'systemctl daemon-reload'`, alguien
editó el `.service`: corre una vez `sudo systemctl daemon-reload && sudo systemctl restart erp-api`.
El primer intento de salud puede dar `000` mientras arranca el servicio; el script reintenta 60 s.

Si cambias `infra/deploy/erp-deploy` en el repo, vuelve a correr el `install` de arriba: la copia
de `/usr/local/sbin` es la que se ejecuta, a propósito (un push no puede cambiar lo que corre como root).

## 4. Registrar el runner de nucleo-erp

En GitHub: **DISTinTheHouse/nucleo-erp → Settings → Actions → Runners → New self-hosted runner**,
elige **Linux** y **ARM64**. La página muestra la versión actual y un **token** (vale 1 hora).
Usa la URL de descarga y el token de esa página en los pasos siguientes.

```bash
sudo mkdir -p /opt/actions-runner/nucleo-erp
sudo chown github-runner:github-runner /opt/actions-runner/nucleo-erp
cd /opt/actions-runner/nucleo-erp

# Descargar y extraer (como github-runner)
sudo -u github-runner curl -o actions-runner.tar.gz -L <URL linux-arm64 que muestra GitHub>
# (opcional) verifica el hash que muestra la página:
# echo "<hash>  actions-runner.tar.gz" | sha256sum -c
sudo -u github-runner tar xzf actions-runner.tar.gz
sudo rm actions-runner.tar.gz

# Dependencias del runner (libicu, etc.)
sudo ./bin/installdependencies.sh

# Pedir el token sin escribirlo en el comando (no queda en el historial).
# Pega SOLO esta línea, Enter, y en "Token:" pega el token (no se ve) + Enter.
read -rsp "Token: " RUNNER_TOKEN; echo

# Registrar (como github-runner)
sudo -u github-runner ./config.sh --unattended \
  --url https://github.com/DISTinTheHouse/nucleo-erp \
  --token "$RUNNER_TOKEN" \
  --name vm-erp-app-dev-nucleo \
  --labels oci-dev \
  --work _work
unset RUNNER_TOKEN
```

Debe terminar con `√ Settings Saved.` Notas:

- `installdependencies.sh` imprime `Unable to locate package libicu80` … `libicu75`: es normal, prueba
  versiones de la más nueva a la más vieja y se queda con `libicu74` (Ubuntu 24.04).
- `404 Not Found` o `Invalid configuration provided for token`: el token no llegó (texto de
  ejemplo, o vacío). Recarga la página de GitHub para sacar uno nuevo y repite el `read`.
- `./svc.sh: command not found`: el registro no se completó; `svc.sh` se crea hasta que sale bien.
- El token no se comparte en chats ni tickets; si se filtra, recarga la página (vence en 1 hora).

`self-hosted`, `linux` y `ARM64` se agregan solos; `oci-dev` es la que usan los workflows
(en la VM de PROD será `oci-prod`).

Servicio systemd (arranca solo al reiniciar la VM):

```bash
cd /opt/actions-runner/nucleo-erp
sudo ./svc.sh install github-runner
sudo ./svc.sh start
sudo ./svc.sh status        # active (running)
```

En GitHub, Settings → Actions → Runners debe mostrar `vm-erp-app-dev-nucleo` en **Idle**.

## 5. Registrar el runner de lazzar-erp

Igual, en otro directorio (cada repo de usuario necesita su propio runner). El token lo genera
quien sea admin de `LuisChavezz/lazzar-erp` (Settings → Actions → Runners → New self-hosted runner,
Linux ARM64) y te lo pasa; vale 1 hora.

```bash
sudo mkdir -p /opt/actions-runner/lazzar-erp
sudo chown github-runner:github-runner /opt/actions-runner/lazzar-erp
cd /opt/actions-runner/lazzar-erp
sudo -u github-runner curl -o actions-runner.tar.gz -L <URL linux-arm64>
sudo -u github-runner tar xzf actions-runner.tar.gz
sudo rm actions-runner.tar.gz
read -rsp "Token: " RUNNER_TOKEN; echo
sudo -u github-runner ./config.sh --unattended \
  --url https://github.com/LuisChavezz/lazzar-erp \
  --token "$RUNNER_TOKEN" \
  --name vm-erp-app-dev-lazzar \
  --labels oci-dev \
  --work _work
unset RUNNER_TOKEN
sudo ./svc.sh install github-runner
sudo ./svc.sh start
```

Los workflows de lazzar-erp están en este repo, en `infra/deploy/lazzar-erp/`. Se copian a
`.github/workflows/` de lazzar-erp, en la rama `develop` (y llegan a `master` con el siguiente merge).

## 6. Encender el despliegue y proteger el runner

En **cada** repo (nucleo-erp y lazzar-erp):

1. **Settings → Secrets and variables → Actions → Variables → New repository variable**:
   `OCI_DEV_DEPLOY` = `true`. Sin ella, el job de despliegue se salta (no queda en cola).
   `OCI_PROD_DEPLOY` se crea hasta que exista la VM de PROD con su runner `oci-prod`.
2. **Settings → Actions → General → Fork pull request workflows from outside collaborators** →
   **Require approval for all external contributors**. Los repos son públicos: así ningún PR de
   un desconocido corre workflows sin que tú lo apruebes.
3. (Recomendado para PROD) **Settings → Environments → oci-prod → Required reviewers**: tú. Cada
   despliegue a PROD esperará tu clic. El environment aparece tras el primer run, o créalo a mano.
4. (Recomendado) **Settings → Branches → Add rule** para `develop` y `main`/`master`: exigir PR
   (sin push directo).

## 7. Probar

- GitHub → Actions → **deploy-oci-dev** → *Run workflow* → rama `develop`.
- O mergea cualquier PR a `develop`.

El log del job muestra cada paso (`git`, `pip`, `migrate`, `collectstatic`, `restart`, salud).

## Diagnóstico

```bash
systemctl list-units 'actions.runner.*'                         # servicios de los runners
journalctl -u 'actions.runner.DISTinTheHouse-nucleo-erp.*' -n 100
ls /opt/actions-runner/nucleo-erp/_diag/                        # logs del runner
journalctl -u erp-api -n 100 ;  journalctl -u erp-web -n 100
sudo -u github-runner sudo -n /usr/local/sbin/erp-deploy api   # repetir un despliegue a mano
```

| Síntoma | Causa probable |
|---|---|
| Job "Waiting for a runner…" | Runner apagado, etiqueta distinta de `oci-dev`, o registrado en otro repo |
| `sudo: a password is required` | Falta `/etc/sudoers.d/github-runner` o el comando no es exactamente `erp-deploy api`/`web` |
| `Falta /etc/erp/deploy.conf` | Paso 3 |
| `Permission denied (publickey)` en git | El `origin` del checkout no usa el alias de la llave (`github-nucleo` / `github-lazzar`) |
| `npm: command not found` | Node no está en `/usr/bin` (instalado con nvm) |
| Salud falla tras el restart | Ver `journalctl -u erp-api` / `erp-web`; el código nuevo ya quedó en disco |

Nota sobre el frontend: `npm run build` reescribe `.next` mientras `erp-web` sigue sirviendo la
versión anterior, así que DEV puede dar errores unos segundos durante el build; si el build
falla, la web queda inestable hasta el siguiente despliegue bueno. Para PROD conviene construir
en un directorio aparte y cambiar de versión con un symlink (pendiente).

## Desinstalar un runner

```bash
cd /opt/actions-runner/nucleo-erp
sudo ./svc.sh stop && sudo ./svc.sh uninstall
sudo -u github-runner ./config.sh remove --token <token de "Remove" en Settings → Runners>
```
