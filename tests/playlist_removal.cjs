// Run from the project root with the virtualenv active and Playwright installed.
const {chromium} = require("playwright");
const {execFileSync} = require("node:child_process");
const assert = require("node:assert/strict");
const pages = JSON.parse(execFileSync("python", ["-c", `
import json, main, time
def page(n):
    items = []
    for i in range(n):
        name = f"Clip {i} [{i:011d}].mp4"
        items.append(dict(name=name, rel="Espanol/"+name, size=123,
                          mtime=int(time.time())+n, channel="Espanol"))
    return main.generate_index_html({"Espanol":items},n,1,"",str(n)*40,latest=items)
print(json.dumps([page(2),page(3)]))
`], {maxBuffer: 8e6}));

(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROMIUM});
  try {
    const page = await browser.newPage();
    let version = 0;
    await page.route("**/*", route => new URL(route.request().url()).pathname === "/" ?
      route.fulfill({contentType:"text/html", body:pages[version]}) : route.fulfill({status:404}));
    await page.goto("http://localhost/");
    const click = selector => page.locator(selector).first().evaluate(button => button.click());
    const queue = () => page.evaluate(() => JSON.parse(localStorage.getItem("ytwatcher:playlist")).map(i=>i.name.split(" [")[0]));
    const toggle = "section.latest li[data-id='00000000000'] .pl-add";
    await click("#pl-autolatest");
    assert.deepEqual(await queue(), ["Clip 0","Clip 1"]);
    await click(toggle);
    version = 1;
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await page.waitForFunction(() => document.querySelectorAll("section.latest li[data-id]").length === 3, null, {timeout:3000});
    assert.deepEqual(await queue(), ["Clip 1","Clip 2"]);
    await page.reload();
    assert.deepEqual(await queue(), ["Clip 1","Clip 2"]);
    await click(toggle);
    assert.deepEqual(await queue(), ["Clip 1","Clip 2","Clip 0"]);
    await click("#pl-clear");
    await page.evaluate(() => localStorage.setItem("ytwatcher:playlist-spanish","1"));
    await page.reload();
    assert.deepEqual(await queue(), []);
    await click("#pl-add-latest");
    assert.equal((await queue()).length, 3);
    for (const [type, timer, manual, next] of [
      ["wifi",false,false,true], ["cellular",false,false,false],
      ["unknown",false,false,false], ["unknown",true,false,true],
      ["cellular",true,false,false], ["wifi",false,true,false]
    ]) {
      const client = await browser.newPage();
      await client.addInitScript(({type,timer}) => {
        Object.defineProperty(navigator,"connection",{value:Object.assign(new EventTarget(),{type})});
        localStorage.setItem("ytwatcher:playlist",JSON.stringify(["First","Second","Last"].map(
          name => ({name,href:name+".mp4",static:true}))));
        localStorage.setItem("ytwatcher:preload-paused","1");
        if (timer) localStorage.setItem("ytwatcher:wifi-confirmed-until",String(Date.now()+60000));
      }, {type,timer});
      await client.route("**/*",route=>new URL(route.request().url()).pathname === "/" ?
        route.fulfill({contentType:"text/html",body:pages[0]}) : route.fulfill({status:404}));
      await client.goto("http://localhost/");
      await client.locator(manual ? "#pl-add-latest" : "#pl-autolatest").evaluate(el=>el.click());
      const names = await client.evaluate(()=>JSON.parse(localStorage.getItem("ytwatcher:playlist")).map(i=>i.name.split(" [")[0]));
      assert.deepEqual(names, next ? ["First","Clip 0","Clip 1","Second","Last"] :
        ["First","Second","Last","Clip 0","Clip 1"]);
      if (type === "unknown" && !timer) {
        await client.evaluate(() => {
          HTMLMediaElement.prototype.play = async function () {};
          Object.defineProperty(HTMLMediaElement.prototype,"src",{writable:true,value:""});
          document.querySelector("#pl-items li a").click();
        });
        // The user confirms Wi-Fi only after Auto-add has already appended the batch.
        await client.locator("#pl-wifi-confirm").click();
        const read = () => client.evaluate(()=>JSON.parse(localStorage.getItem("ytwatcher:playlist"))
          .map(i=>i.name.split(" [")[0]));
        assert.deepEqual(await read(), ["First","Clip 0","Clip 1","Second","Last"]);
        assert.equal(await client.locator("#pl-items .pl-current a").first().textContent(),"First");
        assert.equal(await client.evaluate(()=>localStorage.getItem("ytwatcher:preload-paused")), "1");
        await client.locator("#pl-wifi-confirm").click();
        assert.deepEqual(await read(), ["First","Clip 0","Clip 1","Second","Last"]);
      }
      if (type === "unknown" && timer) {
        // Old pages could save an active timer and a queue with Latest still last.
        await client.evaluate(() => {
          localStorage.setItem("ytwatcher:playlist-autolatest","1");
          localStorage.removeItem("ytwatcher:playlist-prioritized-until");
        });
        await client.reload();
        const restored = await client.evaluate(()=>JSON.parse(localStorage.getItem("ytwatcher:playlist")).map(i=>i.name.split(" [")[0]));
        assert.deepEqual(restored,["First","Clip 0","Clip 1","Second","Last"]);
      }
      await client.close();
    }
    const preload = await browser.newPage();
    await preload.addInitScript(() => {
      Object.defineProperty(navigator, "connection", {value:{type:"wifi"}});
      Object.defineProperty(navigator.serviceWorker, "controller", {value:{}});
      localStorage.setItem("ytwatcher:playlist", JSON.stringify(["First","Last"].map(
        name => ({name,href:name+".mp4",static:true}))));
      const put = Cache.prototype.put;
      Cache.prototype.put = async function (request, response) {
        if (String(request).includes("Clip")) {
          await new Promise(resolve => { window.releaseWrite = resolve; });
          window.releaseWrite = null;
        }
        return put.call(this, request, response);
      };
    });
    await preload.route("**/*", route => {
      const path = decodeURIComponent(new URL(route.request().url()).pathname);
      if (path === "/") return route.fulfill({contentType:"text/html",body:pages[1]});
      if (path.endsWith(".mp4") && !path.includes("Clip 2")) return route.fulfill({body:"media"});
      return route.fulfill({status:404});
    });
    await preload.goto("http://localhost/");
    const order = () => preload.evaluate(() => JSON.parse(localStorage.getItem("ytwatcher:playlist"))
      .map(item => item.name.split(" [")[0]));
    await preload.locator("#pl-autolatest").evaluate(el => el.click());
    for (const expected of [["First","Last"], ["First","Clip 0","Last"]]) {
      await preload.waitForFunction(() => !!window.releaseWrite, null, {timeout:5000});
      assert.deepEqual(await order(), expected);
      await preload.evaluate(() => { window.releaseWrite(); });
    }
    await preload.waitForFunction(() => document.querySelector("#pl-offline-status").textContent.includes("1 failed"),
      null, {timeout:5000});
    assert.deepEqual(await order(), ["First","Clip 0","Clip 1","Last"]);
    // A reload with the initial queue should reuse completed files without a new write.
    await preload.evaluate(() => localStorage.setItem("ytwatcher:playlist-autolatest","1"));
    await preload.reload();
    await preload.waitForFunction(() => document.querySelector("#pl-offline-status").textContent.includes("1 failed"),
      null, {timeout:5000});
    assert.deepEqual(await order(), ["First","Clip 0","Clip 1","Last"]);
    await preload.close();
    console.log("Auto-add waits for each cache write and skips failed media");
    console.log("Wi-Fi, cellular, unknown network, timer and manual ordering passed");
    console.log("Removal, refresh, new arrivals, reload, manual add and Spanish mode passed");
  } finally { await browser.close(); }
})().catch(err=>{console.error(err);process.exitCode=1;});
