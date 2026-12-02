const {test} = require('node:test');
const assert = require('node:assert/strict');

test('Base64 解码保留 atob 对空白、缺省填充和无效字符的行为', async () => {
  const {decodeBase64} = await import('../homeplane/static/base64-bytes.js');
  for (const value of ['', 'AQID', 'Zg', 'Zh==', 'Y Q\t=\n=', '///=']) {
    const bytes = decodeBase64(value);
    assert.deepEqual(Array.from(bytes), Array.from(atob(value), ch => ch.charCodeAt(0)));
    assert.equal(bytes.byteLength, bytes.buffer.byteLength);
  }
  for (const value of ['Zg=', 'YQ===', 'x', '-_', 'Y!Q=', '\u000b']) {
    assert.throws(() => decodeBase64(value), {name: 'InvalidCharacterError'});
  }
});
