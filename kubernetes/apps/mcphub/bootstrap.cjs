// Materialize disposable writable settings. Secret values never enter the
// ConfigMap; group-scoped personal keys cannot authenticate management APIs.
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');

const [seedPath, outputPath, secretDirectory] = process.argv.slice(2);
const settings = JSON.parse(fs.readFileSync(seedPath, 'utf8'));
const groups = ['toy-read', 'toy-write'];
const tokens = ['reader-token', 'writer-token'].map(name =>
  fs.readFileSync(path.join(secretDirectory, name), 'utf8').trim());
const credentials = [...tokens, process.env.ADMIN_PASSWORD || '', process.env.JWT_SECRET || '']
  .map(value => value.trim());
if (credentials.some(value => value.length < 32) || new Set(credentials).size !== 4) {
  throw new Error('Supply four distinct credentials of at least 32 characters');
}
settings.bearerKeys = groups.map((name, i) => ({
  id: name,
  name,
  kind: 'user',
  owner: 'admin',
  enabled: true,
  accessType: 'groups',
  allowedGroups: [settings.groups.find(group => group.name === name).id],
  tokenHash: createHash('sha256').update(tokens[i]).digest('hex'),
}));
fs.mkdirSync(path.dirname(outputPath), { recursive: true, mode: 0o700 });
fs.writeFileSync(outputPath, JSON.stringify(settings, null, 2), { mode: 0o600 });
