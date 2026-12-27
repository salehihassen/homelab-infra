import assert from 'node:assert/strict';
import fs from 'node:fs';
import { setTimeout } from 'node:timers/promises';
import { Client, StreamableHTTPClientTransport, SSEClientTransport }
  from '/app/dist/clients/mcpSdkClient.js';

const base = 'http://127.0.0.1:3000';
assert.deepEqual(fs.readdirSync('/run/mcphub-secrets').sort(), ['reader-token', 'writer-token']);
const reader = fs.readFileSync('/run/mcphub-secrets/reader-token', 'utf8').trim();
const writer = fs.readFileSync('/run/mcphub-secrets/writer-token', 'utf8').trim();
const initial = 'Hello from the disposable MCP';
const deadline = Date.now() + 120_000;
while (true) {
  try {
    const health = await fetch(base + '/health', { signal: AbortSignal.timeout(2000) });
    const connected = (await health.json()).servers?.connected === 1;
    const ready = await fetch(base + '/readyz', { signal: AbortSignal.timeout(2000) });
    await ready.body?.cancel();
    if (ready.status === 200 && connected) break;
  } catch { /* startup has not opened the listener yet */ }
  assert(Date.now() < deadline, 'MCPHub and its toy did not become ready');
  await setTimeout(500);
}
assert.equal((await fetch(base + '/livez', { signal: AbortSignal.timeout(5000) })).status, 200);

async function connect(route, key, mode, sse = false) {
  const client = new Client({ name: 'offline-pilot-check', version: '1' }, {
    capabilities: {}, versionNegotiation: { mode },
  });
  const Transport = sse ? SSEClientTransport : StreamableHTTPClientTransport;
  const transport = new Transport(new URL(base + route), {
    requestInit: { headers: { Authorization: `Bearer ${key}` } },
  });
  try { await client.connect(transport); }
  catch (error) { await client.close(); throw error; }
  return { client, transport };
}

async function rpc(route, key, method, params, session) {
  const headers = { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream' };
  if (key) headers.Authorization = `Bearer ${key}`;
  if (session) headers['Mcp-Session-Id'] = session;
  headers['MCP-Protocol-Version'] = '2025-11-25';
  const response = await fetch(base + route, {
    method: 'POST', headers,
    body: JSON.stringify({ jsonrpc: '2.0', id: 900, method, params }),
    signal: AbortSignal.timeout(10_000),
  });
  const text = await response.text();
  const data = text.split('\n').find(line => line.startsWith('data: '))?.slice(6) || text;
  return { status: response.status, body: data ? JSON.parse(data) : null };
}

const init = { protocolVersion: '2025-11-25', capabilities: {}, clientInfo: { name: 'negative-check', version: '1' } };
if (process.argv[2] === 'revoked') {
  assert.equal((await rpc('/mcp/toy-read', reader, 'initialize', init)).status, 401);
  console.log('Disabled reader key rejected after replacement.');
  process.exit(0);
}
for (const key of [null, 'invalid-token']) {
  assert.equal((await rpc('/mcp/toy-read', key, 'initialize', init)).status, 401);
}
for (const [key, otherGroup] of [[reader, 'toy-write'], [writer, 'toy-read']]) {
  for (const suffix of ['', '/toy', `/${otherGroup}`, '/$smart', `/$smart/${otherGroup}`]) {
    const route = '/mcp' + suffix;
    const response = await rpc(route, key, 'initialize', init);
    // Scope may be rejected during authentication or routing.
    assert([400, 401, 403, 404].includes(response.status), `${route}: unexpected status ${response.status}`);
    const sse = await fetch(base + '/sse' + suffix, {
      headers: { Authorization: `Bearer ${key}` }, signal: AbortSignal.timeout(5000),
    });
    await sse.body?.cancel();
    assert([400, 401, 403, 404].includes(sse.status), `/sse${suffix}: unexpected status ${sse.status}`);
  }
}
const management = await fetch(base + '/api/servers', {
  headers: { Authorization: `Bearer ${reader}` }, signal: AbortSignal.timeout(5000),
});
assert([401, 403].includes(management.status), 'Personal harness key reached management API');

for (const [label, mode, sse] of [
  ['legacy HTTP', 'legacy', false],
  ['modern HTTP', { pin: '2026-07-28' }, false],
  ['legacy SSE', 'legacy', true],
]) {
  const prefix = sse ? '/sse' : '/mcp';
  const read = await connect(`${prefix}/toy-read`, reader, mode, sse);
  const write = await connect(`${prefix}/toy-write`, writer, mode, sse);
  try {
    assert.deepEqual((await read.client.listTools()).tools.map(tool => tool.name), ['toy-get_message']);
    assert.deepEqual((await write.client.listTools()).tools.map(tool => tool.name).sort(),
      ['toy-get_message', 'toy-set_message']);
    if (label === 'legacy HTTP') {
      assert.equal((await read.client.callTool({ name: 'toy-get_message', arguments: {} })).content[0].text, initial);
      // Send a guessed write directly over HTTP, bypassing SDK validation.
      assert.equal(typeof read.transport.sessionId, 'string', 'Missing initialized reader session');
      const denied = await rpc('/mcp/toy-read', reader, 'tools/call',
        { name: 'toy-set_message', arguments: { message: 'forbidden' } }, read.transport.sessionId);
      assert(denied.body?.error || denied.body?.result?.isError, 'Reader executed a hidden write tool');
      assert.match(JSON.stringify(denied.body), /Tool not available/i,
        'Hidden-tool denial must come from tool authorization, not a broken session');
      assert.equal((await read.client.callTool({ name: 'toy-get_message', arguments: {} })).content[0].text, initial);
    }
    if (process.argv[2] !== 'replacement') {
      const message = `written through ${label}`;
      const result = await write.client.callTool({ name: 'toy-set_message', arguments: { message } });
      assert(!result.isError, 'Writer tool failed');
      assert.equal((await read.client.callTool({ name: 'toy-get_message', arguments: {} })).content[0].text, message);
    }
    console.log(`${label}: scoped discovery and tool calls passed`);
  } finally {
    await read.client.close();
    await write.client.close();
  }
}
const settings = JSON.parse(fs.readFileSync('/app/data/mcp_settings.json', 'utf8'));
assert(settings.bearerKeys.every(key => key.tokenHash && !key.token));
assert(!JSON.stringify(settings).includes(reader) && !JSON.stringify(settings).includes(writer));
console.log('Raw harness tokens are absent from writable settings.');
