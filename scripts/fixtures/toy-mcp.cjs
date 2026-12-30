// Dependency-free legacy stdio MCP fixture; no network, files or real actions.
// MCPHub exposes this same server through SSE and Streamable HTTP.
const readline = require('node:readline');
let message = 'Hello from the disposable MCP';
const tools = [
  {
    name: 'get_message', description: 'Read the in-memory toy message',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    annotations: { readOnlyHint: true },
  },
  {
    name: 'set_message', description: 'Replace the in-memory toy message',
    inputSchema: {
      type: 'object', properties: { message: { type: 'string', maxLength: 1000 } },
      required: ['message'], additionalProperties: false,
    },
    annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true },
  },
];
const content = text => ({ content: [{ type: 'text', text }] });
function dispatch(request) {
  switch (request.method) {
    case 'initialize':
      return {
        protocolVersion: '2025-11-25', capabilities: { tools: {} },
        serverInfo: { name: 'disposable-toy', version: '1.0.0' },
      };
    case 'ping': return {};
    case 'tools/list': return { tools };
    case 'tools/call': {
      const { name, arguments: args = {} } = request.params || {};
      if (name === 'get_message') return content(message);
      if (name !== 'set_message') throw { code: -32602, message: 'Unknown tool' };
      if (!args || typeof args !== 'object' || typeof args.message !== 'string' || args.message.length > 1000 ||
          Object.keys(args).some(key => key !== 'message')) {
        throw { code: -32602, message: 'Expected only message: string (at most 1000 characters)' };
      }
      message = args.message;
      return content(message);
    }
    default: throw { code: -32601, message: 'Method not found' };
  }
}
readline.createInterface({ input: process.stdin }).on('line', line => {
  let request;
  try {
    request = JSON.parse(line);
  } catch {
    process.stdout.write(JSON.stringify({
      jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' },
    }) + '\n');
    return;
  }
  try {
    if (!request || typeof request !== 'object' || Array.isArray(request) ||
        request.jsonrpc !== '2.0' || typeof request.method !== 'string') {
      throw { code: -32600, message: 'Invalid request' };
    }
    if (!Object.hasOwn(request, 'id')) return;
    const result = dispatch(request);
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: request.id, result }) + '\n');
  } catch (error) {
    process.stdout.write(JSON.stringify({
      jsonrpc: '2.0', id: request?.id ?? null,
      error: { code: error.code || -32603, message: error.code ? error.message : 'Internal error' },
    }) + '\n');
  }
});
