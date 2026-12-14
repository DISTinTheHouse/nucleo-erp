# Certificado HTTPS del Load Balancer

Para qué: el LB termina TLS. HTTPS es obligatorio porque las cookies de
sesión van `SameSite=None` y exigen `Secure`.

## Emitir (en la VM, Let's Encrypt)

cloud-init ya instala `certbot`, crea `/var/www/letsencrypt` y deja en Nginx
`location /.well-known/acme-challenge/` en los dos hosts. Requisito: los
registros DNS ya apuntan a la IP del LB y el listener HTTP 80 responde.

```bash
sudo certbot certonly --webroot -w /var/www/letsencrypt --cert-name <web_hostname> \
  -d <web_hostname> -d <api_hostname> \
  --key-type rsa --rsa-key-size 2048 \
  --agree-tos -m <correo> --no-eff-email
```

**Siempre `--key-type rsa`.** certbot genera ECDSA por defecto y el cipher
suite por defecto del LB (`oci-default-ssl-cipher-suite-v1`) lo rechaza:
`sslv3 alert handshake failure` en la VM, `Connection was reset` en Windows.

Archivos en `/etc/letsencrypt/live/<web_hostname>/`: `cert.pem`, `chain.pem`,
`privkey.pem` (secreta).

## Subirlo al LB

| Opción | Dónde | Uso |
|---|---|---|
| Administrado por el LB | lb → Certificates and ciphers → Load balancer managed certificates → Add | DEV hoy (`le-dev-2027-03-rsa`, creado a mano) |
| OCI Certificates (importado) | Identity & Security → Certificates → Import | Terraform: su OCID va en `lb_certificate_ids` |

Con OCI Certificates, una renovación se sube como **versión nueva** del mismo
certificado y el listener no cambia. Con el administrado por el LB hay que
crear otro certificado (nombre nuevo, p. ej. `le-dev-AAAA-MM-rsa`), editar el
listener `https` y borrar el anterior.

La llave privada nunca entra en Terraform (quedaría en el state).

## Renovación

`certbot.timer` renueva en la VM sola, pero la copia del LB **no** se
actualiza. Antes del vencimiento (`sudo certbot certificates`) súbela de nuevo.

## Pruebas

```powershell
curl.exe -i --ssl-no-revoke https://<api_hostname>/healthz/
```

```bash
openssl s_client -connect <api_hostname>:443 -servername <api_hostname> </dev/null 2>&1 | grep -E 'subject|Cipher is|alert'
```
