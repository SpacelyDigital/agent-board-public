const {webkit} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');

// Replay a desktop observation and hold the matching archive page so both
// endpoints can be exercised at different points in the same transition.
async function checkSavedTransition(page, historicalPage) {
  const [promoted, other] = historicalPage.rows;
  const key = promoted.provider + ':' + promoted.id;
  const saved = page.locator('#saved-list');
  const savedTitle = title => saved.getByRole('heading', {name:title, exact:true});
  const stateRoute = /\/api\/state(?:\?|$)/;
  const archiveRoute = /\/api\/saved(?:\?|$)/;
  await savedTitle(promoted.title).waitFor();
  let reply;
  const release = new Promise(resolve => { reply = resolve; });
  const confirmed = other.title + ' (archive refreshed)';
  const archiveRequest = page.waitForRequest(archiveRoute);
  await page.route(archiveRoute, async route => {
    await release;
    const rows = historicalPage.rows.map(row => row === other ? {...row, title:confirmed} : row);
    await route.fulfill({json:{...historicalPage, rows}});
  });
  await page.route(stateRoute, async route => {
    const state = await (await route.fetch()).json();
    state.sessions.push({key, id:promoted.id, provider:promoted.provider, title:promoted.title,
      status:'cooking', visible_only:true, started_at:state.now, updated_at:state.now, notification_eligible:false});
    state.saved_count -= 1;
    await route.fulfill({json:state});
  });
  try {
    await page.locator('#cooking-list').getByRole('heading', {name:promoted.title, exact:true}).waitFor();
    await archiveRequest;
    assert.equal(await savedTitle(promoted.title).count(), 0, 'live chat leaves its saved row before the archive replies');
    assert.equal(await savedTitle(other.title).isVisible(), true, 'unrelated saved row stays visible');
    reply();
    await savedTitle(confirmed).waitFor();
    assert.equal(await savedTitle(promoted.title).count(), 0, 'late archive page cannot restore the live chat');
  } finally {
    reply();
    await page.unroute(stateRoute);
    await page.unroute(archiveRoute);
  }
  await savedTitle(promoted.title).waitFor();
}

(async () => {
  const base = process.env.BOARD_QA_URL;
  const token = process.env.BOARD_QA_TOKEN;
  const out = process.env.BOARD_QA_OUT;
  const phase = process.env.BOARD_QA_PHASE || 'workflow';
  const key = 'codex:release-qa-chat';
  const browser = await webkit.launch({headless:true});
  try {
    const context = await browser.newContext({viewport:{width:1180,height:900}});
    const page = await context.newPage();
    const errors=[], external=[], apiRequests=[];
    page.on('pageerror', error => errors.push(String(error)));
    page.on('request', request => { if (new URL(request.url()).pathname.startsWith('/api/')) apiRequests.push({path:new URL(request.url()).pathname,token:request.headers()['x-agent-board-access'] || null}); });
    await context.route('**/*', route => {
      if (!route.request().url().startsWith(base + '/')) { external.push(route.request().url()); return route.abort(); }
      return route.continue();
    });
    await page.addInitScript(({base,token,phase}) => {
      if (location.origin === base && location.pathname === '/') window.__agentBoardAccessToken = token;
      if (phase === 'restart') Object.defineProperty(window, 'webkit', {value:{messageHandlers:{agentBoard:{
        postMessage(value) { if (value?.kind === 'openChat') window.savedOpen = value; }
      }}}});
    }, {base,token,phase});
    await page.goto(base + '/');
    await page.locator('#connection-text').filter({hasText:'Monitoring locally'}).waitFor();
    assert.equal(await page.evaluate(() => '__agentBoardAccessToken' in window), false, 'access token global removed');
    assert.equal(await page.evaluate(token => [localStorage,sessionStorage].some(storage => Object.values(storage).some(value => String(value).includes(token))),token), false, 'access token not persisted in web storage');
    assert.equal(await page.evaluate(async () => (await fetch('/api/state')).status),403, 'bare in-page fetch cannot read private state');
    const card = page.locator(`article[data-key="${key}"]`);
    if (phase === 'restart') {
      assert.equal(await page.locator('#saved-count').textContent(), '103');
      assert(!apiRequests.some(request => request.path === '/api/saved'));
      assert.equal(await page.getByText('Saved Claude thread 0', {exact:true}).count(), 0);
      await page.locator('#saved-archive > summary').click();
      await page.locator('#saved-list li').first().waitFor();
      const claudePage = page.waitForResponse(response =>
        new URL(response.url()).pathname === '/api/saved' && new URL(response.url()).searchParams.get('provider') === 'claude');
      await page.locator('#saved-provider').selectOption('claude');
      await checkSavedTransition(page, await (await claudePage).json());
      await page.locator('#saved-older').click();
      await page.getByText('Saved Claude thread 0',{exact:true}).waitFor();
      assert.equal(await page.locator('#saved-list li').count(),2);
      await page.locator('#saved-provider').selectOption('chatgpt');
      await page.getByText('Saved ChatGPT chat',{exact:true}).waitFor();
      assert.equal(await page.locator('#saved-list li').count(),1);
      assert.equal(await page.locator('#saved-list [data-action]').count(),0);
      await page.getByRole('button',{name:'Open Saved ChatGPT chat in ChatGPT'}).click();
      await page.waitForFunction(()=>window.savedOpen?.url==='https://chatgpt.com/c/00000000-0000-0000-0000-000000000000');
      assert.equal(await page.evaluate(()=>window.savedOpen.provider),'chatgpt');
      await page.locator('#saved-archive > summary').click();
      await page.waitForFunction(()=>document.querySelector('#saved-list').children.length === 0);
      await page.locator('#history > summary').click();
      assert.equal(await page.locator('#history-count').innerText(), '103');
      assert.equal(await page.locator('#history-list article').count(), 100);
      await page.getByRole('button', {name: 'Older reviews'}).click();
      const older = page.locator('article[data-key="codex:archived-000"]');
      await older.locator('[data-action="restore"]').click();
      await older.locator('[data-action="review"]').waitFor();
      assert.equal(await page.locator('#history-count').innerText(), '102');
      await page.getByRole('button', {name: 'Newer reviews'}).click();
      await card.locator('[data-action="restore"]').waitFor();
      await card.locator('[data-action="restore"]').click();
      await card.locator('[data-action="review"]').waitFor();
      assert.equal(await page.locator('html').getAttribute('data-layout'),'ledger');
      await page.screenshot({path:out+'/after-restart-restored.png',fullPage:true});
    } else {
      await card.locator('[data-action="review"]').waitFor();
      assert.equal(await card.locator('.session-title').innerText(),'Disposable release workflow');
      await card.locator('.preview-toggle').click();
      assert.equal(await card.locator('.preview-text').innerText(),'The disposable release draft is ready.');
      await card.locator('[data-action="review"]').click();
      await page.locator('#history > summary').click();
      await card.locator('[data-action="restore"]').waitFor();
      await card.locator('[data-action="restore"]').click();
      await card.locator('[data-action="review"]').waitFor();
      await page.screenshot({path:out+'/board-authenticated.png',fullPage:true});
      await card.locator('[data-action="review"]').click();
      await card.locator('[data-action="restore"]').waitFor();
      // About is a public local page and must not depend on authenticated state.
      await page.goto(base+'/about/#privacy');
      assert.equal(await page.locator('h1').innerText(),'About Agent Board');
      assert.equal(await page.locator('#privacy').evaluate(element=>element.open),true);
      assert.equal(await page.locator('.coffee-link').getAttribute('href'),'https://ko-fi.com/spacelydigital');
      assert.equal(await page.locator('.qr-link').getAttribute('href'),'https://ko-fi.com/spacelydigital');
      assert.equal(await page.locator('.qr-link img').evaluate(element=>element.complete && element.naturalWidth>0),true);
      assert.equal(await page.locator('body').innerText().then(text=>text.includes('Disposable release workflow')),false,'About contains no private chat');
      await page.screenshot({path:out+'/about-desktop.png',fullPage:true});
      await page.locator('.qr-link img').screenshot({path:out+'/qr-rendered.png',scale:'css'});
      await page.setViewportSize({width:390,height:844});
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,'About fits narrow screen');
      await page.screenshot({path:out+'/about-narrow.png',fullPage:true});
      await page.locator('.back-link').click();
      await page.locator('#connection-text').filter({hasText:'Monitoring locally'}).waitFor();
      await page.locator('#history > summary').click();
      await card.locator('[data-action="restore"]').waitFor();
    }
    assert.deepEqual(errors,[],'no JavaScript errors');
    assert.deepEqual(external,[],'no external browser requests');
    const reads=apiRequests.filter(request=>request.path==='/api/state' && request.token===token);
    assert.ok(reads.length>0,'production app.js authenticated state reads');
    assert.ok(apiRequests.filter(request=>/\/(review|restore)$/.test(request.path)).every(request=>request.token===token),'production app.js authenticated mutations');
    fs.writeFileSync(out+'/browser-'+phase+'.json',JSON.stringify({phase,authenticatedReads:reads.length,mutations:apiRequests.filter(request=>/\/(review|restore)$/.test(request.path)).length,externalRequests:external,pageErrors:errors,passed:true},null,2));
    console.log(JSON.stringify({phase,passed:true,authenticatedReads:reads.length}));
  } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exit(1)});
