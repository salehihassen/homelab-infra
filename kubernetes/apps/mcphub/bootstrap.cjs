// Build the first-boot import file. Existing databases retain their own settings.
const fs = require('node:fs');
const path = require('node:path');
const { createHash } = require('node:crypto');

const [seedPath, outputPath, secretDirectory] = process.argv.slice(2);
const settings = JSON.parse(fs.readFileSync(seedPath, 'utf8'));
const encryptionKey = process.env.MCPHUB_CREDENTIAL_ENCRYPTION_KEY || '';
const decoded = Buffer.from(encryptionKey, 'base64');
if (decoded.length !== 32 || decoded.toString('base64') !== encryptionKey) {
  throw new Error('Supply a persistent base64-encoded 32-byte credential encryption key');
}
if (process.env.USE_DB !== 'true' || !process.env.DB_URL?.startsWith('postgresql://')) {
  throw new Error('MCPHub requires a PostgreSQL connection');
}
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
class SeedError extends Error {}

// MCPHub 1.3.15 imports bearer scopes verbatim but generates new group IDs.
// Insert the groups with their seed UUIDs before its first import. The importer
// skips existing names. Never recreate groups deleted from a populated DB.
async function prepareImport() {
  const { BearerKey } = await import('/app/dist/db/entities/BearerKey.js');
  const { initializeDatabase, closeDatabase } = await import('/app/dist/db/connection.js');
  const { Group } = await import('/app/dist/db/entities/Group.js');
  const { User } = await import('/app/dist/db/entities/User.js');
  const db = await initializeDatabase();
  try {
    await db.transaction(async tx => {
      if (await tx.count(User)) return;
      for (const group of settings.groups) {
        const existing = await tx.findOneBy(Group, { name: group.name });
        if (!existing) await tx.insert(Group, group);
        else if (existing.id !== group.id) throw new SeedError('Seed group ID mismatch');
      }
      // The upstream import inserts every listed key until the first user
      // exists. A crash after a key insert must not leave a second valid copy.
      const existingKeys = await tx.find(BearerKey);
      for (const key of existingKeys) {
        const seed = settings.bearerKeys.find(candidate => candidate.tokenHash === key.tokenHash);
        if (!seed || key.name !== seed.name || key.owner !== seed.owner ||
            key.kind !== seed.kind || key.accessType !== seed.accessType ||
            key.allowedGroups?.length !== 1 || key.allowedGroups[0] !== seed.allowedGroups[0]) {
          throw new SeedError('Unexpected or duplicate bearer key during first import');
        }
        settings.bearerKeys = settings.bearerKeys.filter(candidate => candidate !== seed);
      }
    });
    fs.writeFileSync(outputPath, JSON.stringify(settings, null, 2), { mode: 0o600 });
  } finally {
    await closeDatabase();
  }
}

prepareImport().catch(error => {
  console.error(error instanceof SeedError ? error.message : 'Could not prepare MCPHub database import');
  process.exit(1);
});
