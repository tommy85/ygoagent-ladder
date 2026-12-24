// Try new card scripts before they are installed: every card of the environments is loaded in the core, and the latest
// games are played again from their replays.
//   node tools/try_cards.cjs /opt/agent-ladder/engine INSTALLED_BASE NEW_BASE /var/lib/agent-ladder/ladder ENVIRONMENT.json ...
// A base holds cards.cdb and script/. Fails if a card loses its script or has an error it did not have, or if more than
// a quarter of the games go another way: a changed script asks other questions, so a few always do.
// The last line of the output says what was found.
const fs = require('fs'), path = require('path'), {DatabaseSync} = require('node:sqlite');
const GAMES = 200;
const [engine, installed, fresh, data, ...environments] = process.argv.slice(2);
const core = path.dirname(fs.realpathSync(engine + '/node_modules/koishipro-core.js'));
const load = name => require(require.resolve(name, {paths: [engine, core]}));
const {createOcgcoreWrapper, DirScriptReaderEx, SqljsCardReader, playYrpStep, testCard} = load('koishipro-core.js');

(async () => {
  const SQL = await load('sql.js')(), errors = [];
  const open = async base => {
    const wrapper = await createOcgcoreWrapper();
    wrapper.setScriptReader(await DirScriptReaderEx(base));
    wrapper.setCardReader(SqljsCardReader(new SQL.Database(fs.readFileSync(base + '/cards.cdb'))));
    return wrapper;
  };
  const wrong = (wrapper, code) => testCard(wrapper, code).filter(x => x.type === 'ScriptError').map(x => x.message);
  const has = (base, code) => fs.existsSync(base + '/script/c' + code + '.lua');
  const old = await open(installed), next = await open(fresh);
  const pool = [...new Set(environments.flatMap(file => JSON.parse(fs.readFileSync(file)).pool))];
  for (const code of pool) {
    if (!has(fresh, code)) { if (has(installed, code)) errors.push('c' + code + '.lua is gone'); continue; }
    const now = wrong(next, code);
    if (now.length && !(has(installed, code) && wrong(old, code).length)) errors.push(now[0].slice(0, 200));
  }
  const games = new DatabaseSync(data + '/ladder.sqlite3', {readOnly: true}).prepare(
    "SELECT g.match, g.number, g.turns FROM games g JOIN matches m ON m.id = g.match WHERE g.replay_sha256 IS NOT NULL AND m.status = 'done' ORDER BY g.match DESC LIMIT ?").all(GAMES);
  let played = 0, other = 0, said = null;
  next.setMessageHandler((_duel, message, type) => { if (type === 'ScriptError') said ??= message; });
  for (const game of games) {
    const file = path.join(data, 'replays', String(Math.floor(game.match / 1000)).padStart(4, '0'), game.match + '-' + game.number + '.yrp');
    if (!fs.existsSync(file)) continue;
    let turns = 0, asked = false; said = null;
    try {
      for (const {result} of playYrpStep(next, new Uint8Array(fs.readFileSync(file)))) {
        const name = result.message?.constructor.name;
        if (name === 'YGOProMsgNewTurn') turns++;
        if (name === 'YGOProMsgRetry') { asked = true; break; }
      }
    } catch { asked = true; }
    played++;
    if (asked || turns !== game.turns) other++;
    if (said) errors.push(game.match + '-' + game.number + ': ' + said.slice(0, 200));
  }
  if (played >= 20 && other > played / 4) errors.push('too many games go another way');
  console.log(pool.length + ' cards, ' + played + ' games played again, ' + other + ' go another way; errors: ' + errors.length + (errors.length ? ' (' + errors.slice(0, 5).join(' | ').replace(/\s+/g, ' ') + ')' : ''));
  process.exit(errors.length ? 1 : 0);
})().catch(error => { console.log(String(error?.message || error).slice(0, 300)); process.exit(1); });
