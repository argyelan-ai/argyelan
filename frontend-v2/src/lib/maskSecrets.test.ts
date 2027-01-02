/**
 * Secrets in a tool row (command, input, output) are masked with "••••" and
 * never revealed. Fake secrets only. The negative cases matter as much: a
 * masker that eats ports, hashes or prose makes the row useless.
 */
import { describe, expect, it } from "vitest";
import { MASK, maskSecrets, maskTree } from "./maskSecrets";
import windowsSecretCommands from "@/__fixtures__/windows-secret-commands.json";

const FAKE_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4";
const FAKE_SK = "sk-" + "fakeFAKEfake1234567890abcd";
const FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlZmFrZQ";
const HEX64 = "ab".repeat(32);
const FAKE_BEARER = "fakeBearerValue123";

describe("maskSecrets — masks", () => {
  const cases: [string, string, string][] = [
    ["password=", "mysql_config password=hunter2xyz", "hunter2xyz"],
    // `wget`, not `curl`: the repo's own secret scanner reads "curl … token="
    // as a leaked credential even with a fake value.
    ["token=", "wget https://x.test/api?token=abc123def&page=2", "abc123def"],
    ["api_key=", "export OPENAI_API_KEY=fakekey123456", "fakekey123456"],
    ["env TOKEN quoted", "GH_TOKEN='quoted-fake-value'", "quoted-fake-value"],
    ["yaml token:", "token: plainfakevalue", "plainfakevalue"],
    ["Authorization Bearer", `curl -H "Authorization: Bearer ${FAKE_BEARER}" x`, FAKE_BEARER],
    ["Authorization Basic", "Authorization: Basic ZmFrZTpmYWtl", "ZmFrZTpmYWtl"],
    ["bare Bearer", "Bearer abcdefghijkl12345", "abcdefghijkl12345"],
    ["URL user:pass@", "git clone https://bob:s3cr3tPass@git.example.test/r.git", "s3cr3tPass"],
    ["postgres URL", "postgres://mc:dbpassFAKE@db:5432/mc", "dbpassFAKE"],
    ["ssh -p quoted", "sshpass -p 'fakeSshPass' ssh -p 22 me@host", "fakeSshPass"],
    ["sshpass unquoted", "sshpass -p fakeSshPass2 ssh me@host", "fakeSshPass2"],
    ["mysql -p'…'", "mysql -u root -p'fakeDbPw' shop", "fakeDbPw"],
    ["mysql -pSECRET", "mysql -u root -pfakeDbPw2 shop", "fakeDbPw2"],
    ["JSON password", '{"user":"a","password":"jsonFakePw"}', "jsonFakePw"],
    ["JSON secret key", '{"client_secret": "jsonFakeSecret"}', "jsonFakeSecret"],
    ["python dict api_key", "{'api_key': 'dictFakeKey'}", "dictFakeKey"],
    ["--token flag", "gh --token fakeFlagToken run", "fakeFlagToken"],
    ["github token shape", `echo ${FAKE_GH}`, FAKE_GH],
    ["sk- token shape", `key is ${FAKE_SK}`, FAKE_SK],
    ["JWT", `jwt ${FAKE_JWT}`, FAKE_JWT],
    ["64-hex agent token", `X-Agent ${HEX64}`, HEX64],
    ["x-api-key header", "x-api-key: fakeHeaderKey", "fakeHeaderKey"],
    ["Cookie header", "Cookie: session=fakeCookieVal; theme=dark", "fakeCookieVal"],
  ];
  it.each(cases)("%s", (_name, input, secret) => {
    const out = maskSecrets(input);
    expect(out).not.toContain(secret);
    expect(out).toContain(MASK);
  });

  it("keeps the readable part around the secret", () => {
    expect(maskSecrets("git clone https://bob:s3cr3tPass@git.example.test/r.git")).toBe(
      `git clone https://bob:${MASK}@git.example.test/r.git`,
    );
    expect(maskSecrets("wget https://x.test/api?token=abc123def&page=2")).toBe(
      `wget https://x.test/api?token=${MASK}&page=2`,
    );
    expect(maskSecrets('{"user":"a","password":"jsonFakePw"}')).toBe(`{"user":"a","password":"${MASK}"}`);
    expect(maskSecrets("sshpass -p 'fakeSshPass' ssh -p 22 me@host")).toBe(`sshpass -p ${MASK} ssh -p 22 me@host`);
  });

  it("masks a private key block whole", () => {
    const pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAfakefakefake\nBBBBfakefake\n-----END OPENSSH PRIVATE KEY-----";
    expect(maskSecrets(`key:\n${pem}\ndone`)).toBe(`key:\n${MASK}\ndone`);
  });
});

describe("maskSecrets — leaves normal text alone (no false positives)", () => {
  const plain = [
    "ssh -p 22 me@host 'uptime'",
    "mysql -u root -p shop",
    "Read the password reset docs before you change the token flow.",
    "max_tokens: 4096",
    "git log --oneline 0123456789abcdef0123456789abcdef01234567",
    "http://localhost:3000/@vite/client",
    "npm run test -- --reporter=dot",
    "risk-assessment-framework-document-final",
    "primary_key=True",
    "The tokenizer splits words.",
    "docker compose -p mission-control up -d",
    "a.txt\nb.txt",
  ];
  it.each(plain)("%s", (text) => {
    expect(maskSecrets(text)).toBe(text);
  });

  it("is idempotent", () => {
    const once = maskSecrets("password=hunter2xyz token: abc");
    expect(maskSecrets(once)).toBe(once);
  });
});

type WindowsCase = { name: string; in: string[]; out: string[] };

describe("maskSecrets — Windows command secrets (shared table)", () => {
  it.each(
    (windowsSecretCommands.cases as WindowsCase[]).map((c) => [c.name, c.in, c.out] as const),
  )("%s", (_name, input, output) => {
    expect(maskSecrets(input.join(""))).toBe(output.join("").replaceAll("{HIDDEN}", MASK));
  });
});

describe("maskSecrets — linear on a 64 KB line", () => {
  const secret = ["P@55", "w0rd!"].join("");
  const repeatTo = (unit: string, n: number) =>
    unit.repeat(Math.ceil(n / unit.length)).slice(0, n);
  const builders: [string, (n: number) => string][] = [
    ["net user form", (n) => repeatTo(`net user alice ${secret}\n`, n)],
    ["net user near miss", (n) => repeatTo("the net user count grew\n", n)],
    ["net user switch near miss", (n) => repeatTo("net user alice /active:no\n", n)],
    ["ConvertTo-SecureString form", (n) =>
      repeatTo(`ConvertTo-SecureString '${secret}' -AsPlainText -Force\n`, n)],
    ["ConvertTo-SecureString near miss", (n) =>
      repeatTo("ConvertTo-SecureString $variable\n", n)],
    ["ConvertTo-SecureString unclosed", (n) =>
      "ConvertTo-SecureString '" + "a".repeat(Math.max(0, n - 24))],
    ["only single quotes", (n) => "'".repeat(n)],
    ["only double quotes", (n) => '"'.repeat(n)],
    ["JSON in a CSV cell", (n) => repeatTo('{""id"":""7"",""name"":""x""}', n)],
    ["quotes beside the command", (n) => "ConvertTo-SecureString $x\n" + "'".repeat(n)],
    ["backtick quotes beside the command", (n) => "ConvertTo-SecureString $x\n" + '"`'.repeat(n / 2)],
    ["cmdkey switches", (n) => repeatTo("cmdkey /", n)],
    ["one cmdkey, many switches", (n) => "cmdkey" + " /a".repeat(n / 3)],
    ["net user switches", (n) => "net user" + " /a".repeat(n / 3)],
    ["ssh and nothing", (n) => repeatTo("ssh -a b c ", n)],
    ["cmdkey form", (n) =>
      repeatTo(`cmdkey /add:host /user:alice /pass:${secret}\n`, n)],
    ["cmdkey near miss", (n) => repeatTo("cmdkey /add:host /user:alice\n", n)],
    ["cmdkey unclosed quote", (n) =>
      "cmdkey /add:host /user:alice /pass:\"" + "a".repeat(Math.max(0, n - 45))],
  ];
  const timeOf = (fn: () => void): number => {
    let loops = 0;
    let total = 0;
    while (total < 4 && loops < 2000) {
      const start = performance.now();
      fn();
      total += performance.now() - start;
      loops += 1;
    }
    return total / Math.max(1, loops);
  };
  it.each(builders)("%s", (_name, build) => {
    const short = build(16384);
    const long = build(65536);
    let shortTime = Infinity;
    let longTime = Infinity;
    for (let round = 0; round < 3; round += 1) {
      shortTime = Math.min(shortTime, timeOf(() => maskSecrets(short)));
      longTime = Math.min(longTime, timeOf(() => maskSecrets(long)));
      if (longTime <= Math.max(50, 8 * shortTime)) break;
    }
    // Below 50 ms the ratio of two tiny times is noise; what grows with the square takes seconds here.
    expect(longTime).toBeLessThanOrEqual(Math.max(50, 8 * shortTime));
    expect(longTime).toBeLessThan(1000);
  });
});

describe("maskSecrets — escaped quotes never double the work", () => {
  // A few more pairs took minutes. Grown step by step, so a fault ends here and not never.
  it.each([
    ["account", [14, 18, 22, 26], (n: number) => "net user " + '\\"a"'.repeat(n)],
    ["JSON", [3, 4, 5, 6], (n: number) => "net user " + '{\\"id\\":\\"7\\",\\"n\\":\\"x\\"},'.repeat(n)],
    ["switch", [14, 18, 22, 26], (n: number) => "cmdkey /" + '\\"a"'.repeat(n)],
  ] as const)("%s", (_name, steps, build) => {
    for (const n of [...steps, 10_000]) {
      const start = performance.now();
      maskSecrets(build(n));
      expect(performance.now() - start, `${n} times`).toBeLessThan(n < 100 ? 50 : 500);
    }
  });
});

describe("maskTree", () => {
  it("masks a secret-named key's value whole and the shapes in every other string", () => {
    const out = maskTree({
      command: `curl -H 'Authorization: Bearer ${FAKE_BEARER}1' x`,
      headers: { Authorization: "opaque" },
      api_key: "noShapeAtAll",
      input_tokens: 120,
      list: ["password=fakeInList"],
      file_path: "a/b.py",
    });
    const json = JSON.stringify(out);
    expect(json).not.toContain(`${FAKE_BEARER}1`);
    expect(json).not.toContain("opaque");
    expect(json).not.toContain("noShapeAtAll");
    expect(json).not.toContain("fakeInList");
    expect(out).toMatchObject({ input_tokens: 120, file_path: "a/b.py" });
  });
});
