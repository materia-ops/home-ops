/**
 * Makes a restored copy of Seerr safe to start beside the live one, and turns
 * on Authentik sign-in. Runs before every start, rewrites settings.json and
 * clears each user's own notification tokens from the database.
 *
 * Reads CONFIG_DIRECTORY, APPLICATION_URL, OIDC_ISSUER_URL, OIDC_CLIENT_ID and
 * OIDC_CLIENT_SECRET. Exits non-zero, so Seerr does not start, when one is
 * missing or when the restored settings or database are not there.
 */
const fs = require("node:fs");
const path = require("node:path");
const { DatabaseSync } = require("node:sqlite");

function required(name) {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is not set`);
  return value;
}

const configDirectory = required("CONFIG_DIRECTORY");
const settingsPath = path.join(configDirectory, "settings.json");
const databasePath = path.join(configDirectory, "db", "db.sqlite3");

if (!fs.statSync(databasePath).size) {
  throw new Error("the restored database is empty");
}

const settings = JSON.parse(fs.readFileSync(settingsPath, "utf8"));
if (!settings.public?.initialized) {
  throw new Error("the restored settings are not from a configured Seerr");
}

settings.radarr = [];
settings.sonarr = [];

const agents = Object.values(settings.notifications.agents);
for (const agent of agents) agent.enabled = false;

delete settings.main.apiKey;
settings.main.applicationUrl = required("APPLICATION_URL");
settings.main.oidcLogin = true;
settings.oidc = {
  providers: [
    {
      slug: "authentik",
      name: "Authentik",
      issuerUrl: required("OIDC_ISSUER_URL"),
      clientId: required("OIDC_CLIENT_ID"),
      clientSecret: required("OIDC_CLIENT_SECRET"),
      newUserLogin: false,
    },
  ],
};

const database = new DatabaseSync(databasePath);
database.exec(`
  BEGIN;
  UPDATE user_settings SET
    pushbulletAccessToken = NULL,
    pushoverApplicationToken = NULL,
    pushoverUserKey = NULL,
    telegramChatId = NULL;
  DELETE FROM user_push_subscription;
  COMMIT;
`);
database.close();

const temporaryPath = `${settingsPath}.prepare`;
fs.writeFileSync(temporaryPath, JSON.stringify(settings, undefined, " "), {
  mode: 0o600,
});
fs.renameSync(temporaryPath, settingsPath);

console.log(
  `prepared: servers removed, ${agents.length} notification agents off, personal tokens cleared, API key dropped, Authentik sign-in on`,
);
