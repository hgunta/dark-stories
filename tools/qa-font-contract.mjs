import { chromium } from '/tmp/ds-playwright/node_modules/playwright/index.mjs';
import assert from 'node:assert/strict';
const browser = await chromium.launch({headless:true});
try {
  for (const width of [390, 1100]) {
    const page = await browser.newPage({viewport:{width,height:850}});
    const errors=[];
    page.on('pageerror', e=>errors.push(e.message));
    // Isolated candidate only. No outside network, data collection, or paid moderator.
    await page.route('**/*', route => new URL(route.request().url()).hostname==='127.0.0.1'
      ? route.continue() : route.abort());
    await page.goto('http://127.0.0.1:8765/', {waitUntil:'domcontentloaded'});
    await page.locator('#start-game:not([disabled])').waitFor();
    const check=async (selector)=>{
      const family=await page.locator(selector).first().evaluate(el=>getComputedStyle(el).fontFamily);
      assert.match(family,/^["']?Jersey 15["']?(?:,|$)/, selector+' first family');
    };
    for(const selector of ['.brand-wordmark','#featured-title','#featured-premise','#start-game','#browse-cases']) await check(selector);
    await page.locator('#browse-cases').click();
    await page.locator('#case-grid .case-tile').first().click();
    await page.locator('#game-view').waitFor({state:'visible'});
    for(const selector of ['#playing-title','#premise','#input','#send','#hint']) await check(selector);
    await page.locator('#chat').evaluate(el=>{const msg=document.createElement('div');msg.className='msg bot';msg.textContent='QA fixture';el.append(msg);});
    await check('#chat .msg.bot');
    assert.equal(errors.length,0,'Unexpected JavaScript error');
    await page.close();
    console.log('Isolated font and case navigation contract passed at '+width+'px');
  }
} finally {await browser.close();}
