// Compiles a contract here into its .json (its ABI and bytecode, the compiler and settings
// used, and the source's SHA-256), so anyone can rebuild it and check the bytecode.
//
//   In an empty folder:   npm install solc@0.8.28 @openzeppelin/contracts@5.0.2
//   then, from there:     node <path to this repo>/contracts/build.js [contract]
//
// [contract] is MemoriaAnchor (the default), MemoriaOTCEscrow, MemoriaStaking or
// test/TestToken (a token for the local tests only). The tests check that each .json was
// built from the .sol next to it.
//
// It also writes <contract>.standard-input.json: the exact Solidity standard-JSON input of
// the build (compiler settings, with OpenZeppelin's files inlined), to verify the contract
// on a block explorer with solc 0.8.28.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const solc = require(require.resolve('solc', { paths: [process.cwd()] }));

const name = process.argv[2] || 'MemoriaAnchor';
const contract = path.basename(name);
const src = path.join(__dirname, `${name}.sol`);
const out = path.join(__dirname, `${name}.json`);
const standardOut = path.join(__dirname, `${name}.standard-input.json`);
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
const imported = {};
function findImports(file) {
  try {
    const found = require.resolve(file, { paths: [process.cwd()] });
    if (file.startsWith('@openzeppelin/contracts/')) {
      openzeppelin = require(require.resolve('@openzeppelin/contracts/package.json',
        { paths: [process.cwd()] })).version;
    }
    imported[file] = fs.readFileSync(found, 'utf8');
    return { contents: imported[file] };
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
// (the same input with every imported file inlined, in name order)
const standard = { ...input, sources: { ...input.sources } };
for (const file of Object.keys(imported).sort()) standard.sources[file] = { content: imported[file] };
fs.writeFileSync(standardOut, JSON.stringify(standard, null, 1) + '\n');
console.log(`Built ${path.basename(out)} (${c.evm.bytecode.object.length / 2} bytes).`);
