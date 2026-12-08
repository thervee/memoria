// Compiles MemoriaAnchor.sol into MemoriaAnchor.json (its ABI and bytecode, the compiler and
// settings used, and the source's SHA-256), so anyone can rebuild it and check the bytecode.
//
//   In an empty folder:   npm install solc@0.8.28
//   then, from there:     node <path to this repo>/contracts/build.js
//
// The tests check that MemoriaAnchor.json was built from the MemoriaAnchor.sol next to it.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const solc = require(require.resolve('solc', { paths: [process.cwd()] }));

const src = path.join(__dirname, 'MemoriaAnchor.sol');
const out = path.join(__dirname, 'MemoriaAnchor.json');
const source = fs.readFileSync(src, 'utf8');
const settings = {
  optimizer: { enabled: true, runs: 200 },
  evmVersion: 'paris', // (no newer opcodes: runs on Robinhood Chain and Base alike)
  metadata: { bytecodeHash: 'none' },
};
const input = {
  language: 'Solidity',
  sources: { 'MemoriaAnchor.sol': { content: source } },
  settings: { ...settings, outputSelection: { '*': { '*': ['abi', 'evm.bytecode.object', 'evm.deployedBytecode.object'] } } },
};
const result = JSON.parse(solc.compile(JSON.stringify(input)));
for (const e of result.errors || []) {
  console.error(e.formattedMessage);
  if (e.severity === 'error') process.exit(1);
}
const c = result.contracts['MemoriaAnchor.sol'].MemoriaAnchor;
fs.writeFileSync(out, JSON.stringify({
  contract: 'MemoriaAnchor',
  compiler: `solc ${solc.version()}`,
  settings,
  // (of the source with Unix line endings, so a Windows checkout gives the same hash)
  source_sha256: crypto.createHash('sha256').update(source.replace(/\r\n/g, '\n')).digest('hex'),
  abi: c.abi,
  bytecode: `0x${c.evm.bytecode.object}`,
  deployed_bytecode: `0x${c.evm.deployedBytecode.object}`,
}, null, 1) + '\n');
console.log(`Built ${path.basename(out)} (${c.evm.bytecode.object.length / 2} bytes).`);
