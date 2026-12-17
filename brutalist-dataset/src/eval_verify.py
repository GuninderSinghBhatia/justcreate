from pathlib import Path
from playwright.sync_api import sync_playwright
import json
from src.eval_generate import ROOT

with sync_playwright() as p:
    browser=p.chromium.launch()
    page=browser.new_page()
    errors=[]
    page.on('pageerror',lambda err:errors.append(str(err)))
    page.goto((ROOT/'index.html').as_uri())
    page.set_default_timeout(4500)
    assert page.locator('#stats').is_hidden()
    page.locator('#cards img').first.click()
    page.locator('dialog button').click()
    page.click('#mobile')
    page.wait_for_function("Array.from(document.querySelectorAll('article img')).every(x=>x.complete && x.naturalWidth===390)")
    page.click('#code')
    assert page.locator('article pre').first.inner_text()
    page.locator('article select').first.select_option('4')
    page.locator('article button').first.click()
    page.reload()
    assert page.locator('article select').first.input_value()=='4'
    page.click('#blind')
    assert page.locator('#stats').is_visible()
    with page.expect_download() as info:
        page.click('#save')
    assert len(json.loads(info.value.path().read_text(encoding='utf8')))==len(json.loads((ROOT/'metrics.json').read_text()))
    page.click('#next')
    page.click('#prev')
    page.set_viewport_size({'width':390,'height':844})
    assert page.evaluate('document.documentElement.scrollWidth<=390')
    assert not errors,errors
    print(page.locator('#stats').inner_text()[:600])
    browser.close()
