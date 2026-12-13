// Writes the config file immich-server reads (IMMICH_CONFIG_FILE) and exits. Run by the container's
// command before Immich starts (services/immich/plugin.yaml).
//
// Why a file written at start: Immich takes its settings from one config file or from the admin
// UI, and the OAuth client secret has no `_FILE` form (only the DB_* and REDIS_PASSWORD variables
// do). A config file holding the secret must therefore not be a rendered or tracked file. This
// script merges the tracked, secret-free template with the Google OAuth client the stack already
// holds as file secrets, and writes the result inside the container, readable by root only.
//
// Google sign-in is on when the render derived a public URL (the edge is enabled) and both halves
// of the OAuth client have a value; otherwise it stays off and password login is the way in.
//
// IMMICH_SSO_ONLY=1 (the render sets it when the operator serves Immich on an address of their
// own, `site: IMMICH_PUBLIC_URL`) makes Google sign-in the only way in: password login and passkeys
// are turned off, and without a working Google client this script fails instead of writing a
// config, so Immich is not started either open or locked.
//
// usage: node write-config.mjs <template.json>
import { chmodSync, readFileSync, writeFileSync } from 'node:fs';

function readSecretFile(envName) {
  const path = process.env[envName];
  if (!path) {
    return '';
  }
  return readFileSync(path, 'utf8').trim();
}

const templatePath = process.argv[2];
const outputPath = process.env.IMMICH_CONFIG_FILE;
if (!templatePath || !outputPath) {
  console.error('write-config: usage: node write-config.mjs <template.json>, with IMMICH_CONFIG_FILE set');
  process.exit(2);
}

const config = JSON.parse(readFileSync(templatePath, 'utf8'));
const publicUrl = (process.env.IMMICH_PUBLIC_URL || '').replace(/\/+$/, '');
const clientId = readSecretFile('OAUTH2_PROXY_CLIENT_ID_FILE');
const clientSecret = readSecretFile('OAUTH2_PROXY_CLIENT_SECRET_FILE');
const ssoOnly = process.env.IMMICH_SSO_ONLY === '1';

if (publicUrl && clientId && clientSecret) {
  config.oauth = {
    ...config.oauth,
    enabled: true,
    clientId,
    clientSecret,
    // Google refuses the phone apps' custom-scheme redirect (app.immich:///oauth-callback), so the
    // apps are sent through Immich's own https route, which forwards to it.
    mobileOverrideEnabled: true,
    mobileRedirectUri: `${publicUrl}/api/oauth/mobile-redirect`,
  };
  config.server = { ...config.server, externalDomain: publicUrl };
  console.log(`write-config: Google sign-in on for ${publicUrl}`);
} else {
  config.oauth = { ...config.oauth, enabled: false };
  const missing = [
    publicUrl ? '' : 'IMMICH_PUBLIC_URL',
    clientId ? '' : 'OAUTH2_PROXY_CLIENT_ID',
    clientSecret ? '' : 'OAUTH2_PROXY_CLIENT_SECRET',
  ].filter(Boolean);
  if (ssoOnly) {
    // Password login on would be an open door on a public address; password login off with no
    // Google client would be a locked one. Neither: fail, so the command never reaches start.sh.
    console.error(
      `write-config: refusing to start Immich: site IMMICH_PUBLIC_URL is set, which allows Google ` +
        `sign-in only, and there is no value for ${missing.join(', ')}. Set the Google client ` +
        `(ordo secrets set), or remove IMMICH_PUBLIC_URL from site, then ordo apply.`,
    );
    process.exit(1);
  }
  console.log(`write-config: Google sign-in off (no value for ${missing.join(', ')}); password login only`);
}

if (ssoOnly) {
  config.passwordLogin = { ...config.passwordLogin, enabled: false };
  config.passkey = { ...config.passkey, enabled: false };
  // Only an account an admin created for that Google address signs in; the login page goes
  // straight to Google, since no other way in is left to offer.
  config.oauth = { ...config.oauth, autoRegister: false, autoLaunch: true };
  console.log('write-config: Google sign-in only (password login and passkeys off)');
}

writeFileSync(outputPath, `${JSON.stringify(config, null, 2)}\n`, { mode: 0o600 });
chmodSync(outputPath, 0o600);
