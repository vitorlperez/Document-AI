# Conectores no self-host

Cada instalação registra o **próprio** app OAuth em cada provedor (não existe app compartilhado). As credenciais vão no
`deploy/self-host/.env`; os redirect URIs derivam de `PUBLIC_APP_URL`. Depois de editar o `.env`:
`docker compose up -d` (recria api/worker/beat).

Gere uma chave Fernet por provedor (guarde-as: sem elas os tokens salvos ficam ilegíveis):

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

## Google Drive (app OAuth "Interno" do Workspace)

Requer uma organização Google Workspace. Com tipo de usuário **Interno**, só contas do seu domínio autorizam o app e não
há verificação do Google para o escopo restrito `drive.readonly`.

1. No [Google Cloud Console](https://console.cloud.google.com/), crie (ou escolha) um projeto.
2. **APIs e serviços → Biblioteca:** ative a **Google Drive API**.
3. **APIs e serviços → Tela de consentimento OAuth:** tipo de usuário **Interno**; informe nome do app e e-mails de
   suporte/contato.
4. Em **Acesso a dados** (Scopes), adicione `https://www.googleapis.com/auth/drive.readonly`.
5. **Credenciais → Criar credenciais → ID do cliente OAuth**, tipo **Aplicativo da Web**. Em *URIs de redirecionamento
   autorizados* ponha `<PUBLIC_APP_URL>/api/data-sources/google/oauth/callback`
   (ex.: `https://arquivio.example.com/api/data-sources/google/oauth/callback`).
6. No `.env`:
   ```
   GOOGLE_OAUTH_CLIENT_ID=<id do cliente>
   GOOGLE_OAUTH_CLIENT_SECRET=<segredo do cliente>
   GOOGLE_TOKEN_ENCRYPTION_KEY=<chave Fernet>
   ```
7. `docker compose up -d` e conecte o Drive em *Fontes de dados* no app.

> Os **robôs Drive (conta de serviço por organização)** são um recurso do modo hospedado. No self-host ficam desligados
> (`GOOGLE_DRIVE_SA_ENABLED=false` fixo no compose); use apenas o OAuth acima.

## OneDrive e SharePoint (Microsoft Entra ID)

1. No [portal do Entra](https://entra.microsoft.com/) → **Aplicativos → Registros de aplicativos → Novo registro**.
   Tipos de conta: "Somente este diretório". Plataforma **Web** com dois redirect URIs:
   - `<PUBLIC_APP_URL>/api/data-sources/onedrive/oauth/callback`
   - `<PUBLIC_APP_URL>/api/data-sources/sharepoint/oauth/callback`
2. **Permissões de API → Microsoft Graph → Delegadas:** `openid`, `profile`, `offline_access`, `User.Read`,
   `Files.Read` (OneDrive) e `Sites.Read.All` (SharePoint; exige consentimento de administrador).
3. **Certificados e segredos → Novo segredo do cliente**; copie o *valor*.
4. No `.env`:
   ```
   MICROSOFT_OAUTH_CLIENT_ID=<ID do aplicativo (cliente)>
   MICROSOFT_OAUTH_CLIENT_SECRET=<valor do segredo>
   MICROSOFT_TOKEN_ENCRYPTION_KEY=<chave Fernet>
   ```

## Notion

1. Em [notion.so/my-integrations](https://www.notion.so/my-integrations) crie uma integração **pública** (OAuth).
2. Redirect URI: `<PUBLIC_APP_URL>/api/data-sources/notion/oauth/callback`.
3. No `.env`:
   ```
   NOTION_OAUTH_CLIENT_ID=<OAuth client ID>
   NOTION_OAUTH_CLIENT_SECRET=<OAuth client secret>
   NOTION_TOKEN_ENCRYPTION_KEY=<chave Fernet>
   ```
4. Cada usuário escolhe, na tela de autorização do Notion, as páginas que o Arquivio pode ler.
