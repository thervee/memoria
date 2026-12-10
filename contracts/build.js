// Compiles a contract here into its .json (its ABI and bytecode, the compiler and settings
// used, and the source's SHA-256), so anyone can rebuild it and check the bytecode.
//
//   In an empty folder:   npm install solc@0.8.28 @openzeppelin/contracts@5.0.2
//   then, from there:     node <path to this repo>/contracts/build.js [contract]
//
// [contract] is MemoriaAnchor (the default), MemoriaOTCEscrow or test/TestToken (a token
// for the local tests only). The tests check that each .json was built from the .sol next
// to it.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const solc = require(require.resolve('solc', { paths: [process.cwd()] }));

const name = process.argv[2] || 'MemoriaAnchor';
const contract = path.basename(name);
const src = path.join(__dirname, `${name}.sol`);
const out = path.join(__dirname, `${name}.json`);
const source = fs.readFileSync(src, 'utf8');
const settings = {
  optimizer: { enabled: true, runs: 200 },
  evmVersion: 'paris', // (no newer opcodes: runs on Robinhood Chain and Base alike)
  metadata: { bytecodeHash: 'none' },
};
const input = {
  language: 'Solidity',
  sources: { [`${contract}.sol`]: { content: source } },
  settings: { ...settings, outputSelection: { '*': { '*': ['abi', 'evm.bytecode.object', 'evm.deployedBytecode.object'] } } },
};
// (OpenZeppelin's files, from the folder this is run in)
let openzeppelin = null;
function findImports(file) {
  try {
    const found = require.resolve(file, { paths: [process.cwd()] });
    if (file.startsWith('@openzeppelin/contracts/')) {
      openzeppelin = require(require.resolve('@openzeppelin/contracts/package.json',
        { paths: [process.cwd()] })).version;
    }
    return { contents: fs.readFileSync(found, 'utf8') };
  } catch (e) {
    return { error: `${file} not found: run npm install @openzeppelin/contracts@5.0.2 here` };
  }
}
const result = JSON.parse(solc.compile(JSON.stringify(input), { import: findImports }));
for (const e of result.errors || []) {
  console.error(e.formattedMessage);
  if (e.severity === 'error') process.exit(1);
}
const c = result.contracts[`${contract}.sol`][contract];
fs.writeFileSync(out, JSON.stringify({
  contract,
  compiler: `solc ${solc.version()}`,
  ...(openzeppelin ? { openzeppelin: `@openzeppelin/contracts ${openzeppelin}` } : {}),
  settings,
  // (of the source with Unix line endings, so a Windows checkout gives the same hash)
  source_sha256: crypto.createHash('sha256').update(source.replace(/\r\n/g, '\n')).digest('hex'),
  abi: c.abi,
  bytecode: `0x${c.evm.bytecode.object}`,
  deployed_bytecode: `0x${c.evm.deployedBytecode.object}`,
}, null, 1) + '\n');
console.log(`Built ${path.basename(out)} (${c.evm.bytecode.object.length / 2} bytes).`);
