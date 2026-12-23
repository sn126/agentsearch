# Google setup for the deployment (operator, once)

What it enables: **Sign in with Google** for Drive connectors and Google single sign-on for
workspaces. About 10 minutes, in a browser signed in to the Google account that should own the app.

Values used below (replace the host with your `AS_PUBLIC_URL`; if it carries a path such as `/agentsearch`, the path
comes before `/v1`):
- Origin: `https://search.example.com`
- Redirect URIs, which Google matches exactly:
  - `https://search.example.com/v1/connectors/oauth/callback` (connectors)
  - `https://search.example.com/v1/auth/oidc/callback` (single sign-on)

## 1. Project and APIs
1. Create a project, for example `agentsearch-prod`: https://console.cloud.google.com/projectcreate
2. With that project selected, turn on the Drive API and the Admin SDK API:
   https://console.cloud.google.com/flows/enableapi?apiid=drive.googleapis.com,admin.googleapis.com

## 2. Consent screen (Google Auth Platform)
1. https://console.cloud.google.com/auth/overview → **Get started**.
2. App name `agentsearch`; user support email: yours. Audience: **External**. Contact email: yours. Agree, **Create**.
3. **Data access** → **Add or remove scopes**: `openid`, `.../auth/userinfo.email`, `.../auth/drive.readonly` → Update → Save.
4. **Audience** → under Test users, **Add users**: the Google accounts that will try it (up to 100 while the app is in
   testing). They see a "Google hasn't verified this app" notice and click Continue; that is expected until Google
   verifies the app (Drive read access is a restricted scope; verification is a separate, later step).

## 3. OAuth client
1. https://console.cloud.google.com/auth/clients → **Create client** → Application type **Web application**, name
   `agentsearch production`.
2. **Authorized redirect URIs** → add both redirect URIs above. **Create**.
3. Keep the dialog open (Google shows the client secret only now), or download the JSON.

## 4. Give the client to the deployment
Add both values to the deployment's settings, then restart the API and the worker. Enter the secret with an editor on
the server; do not paste it into a chat or a shell command that ends up in your history.

```sh
AS_OAUTH_GOOGLE_CLIENT_ID=<client id>.apps.googleusercontent.com
AS_OAUTH_GOOGLE_CLIENT_SECRET=<client secret>
```

- Single host: `sudoedit /etc/agentsearch/agentsearch.env`, then `dc up -d api worker` ([operations.md](operations.md)
  explains `dc`).
- Development: the root `.env`, then restart `make dev`.
- Kubernetes: add the keys to the Secret named in `secrets.existingSecret` ([install.md](install.md) section 2.1).

## 5. Single sign-on for a workspace (optional, per workspace)
In the product: Settings → Single sign-on → issuer `https://accounts.google.com`, the same client ID and secret,
allowed domain = your Workspace domain → Test connection → Save.
