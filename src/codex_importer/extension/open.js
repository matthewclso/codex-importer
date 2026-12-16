chrome.action.onClicked.addListener(tab => {
  const source = /^https:\/\/claude\.ai\/code(?:[/?#]|$)/.test(tab.url || "") ? tab.id : "";
  chrome.tabs.create({url: chrome.runtime.getURL("connect.html#" + source)});
});
