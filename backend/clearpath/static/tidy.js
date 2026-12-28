// On every page. Once nobody is signed in as the resident, nothing about their home stays in this browser.
if (!("resident" in document.body.dataset)) {
  try {
    localStorage.removeItem("clearpath-open"); // celebrate.js
  } catch {
    // No storage, so there is nothing in it.
  }
}
