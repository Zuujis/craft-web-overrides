//! Host mode: a page that runs this app in an `<iframe>` with `?host=parent` opens files in it and stores what it
//! saves, instead of the browser downloading them. The messages are `craft-web-host`'s, the contract every Craft
//! app's web build speaks:
//!
//! - `ready` once the app listens; the page sends a file then. The app reads `bytes`, not a `File`.
//! - `open` (from the page) opens a file as one picked with File › Open.
//! - `save` (to the page) carries every file the app would otherwise download. `saveAs` says that the file is the
//!   document's from now on: it has a document format and a name the document did not have.
//! - `dirty` whenever unsaved changes appear or go away; `failed` when the app couldn't start or refused a file.
//!
//! Without such a page every function here does nothing, and the app is the usual one with downloads.

use std::cell::RefCell;

use craft_web_host::web::{FileData, Host, Message};

/// The largest file taken from the page, refused before it is copied into the app's memory.
const MAX_OPEN_BYTES: f64 = (512u32 << 20) as f64;

struct Bridge {
    host: Host,
    /// The extensions of files that hold a whole document.
    documents: &'static [&'static str],
    /// The name of the document's file, as the page knows it.
    name: Option<String>,
}

thread_local! {
    static BRIDGE: RefCell<Option<Bridge>> = const { RefCell::new(None) };
}

/// Finds the page that hosts the app, if one does.
pub fn connect(app: &'static str, canvas: &web_sys::HtmlCanvasElement, documents: &'static [&'static str]) {
    if let Some(host) = Host::connect(app, canvas) {
        BRIDGE.with(|b| *b.borrow_mut() = Some(Bridge { host, documents, name: None }));
    }
}

/// The page's host. The borrow ends here: a page may answer while a message is still being sent.
fn host() -> Option<Host> {
    BRIDGE.with(|b| b.borrow().as_ref().map(|bridge| bridge.host.clone()))
}

/// Whether a page hosts the app. Not every app has to know.
#[allow(dead_code)]
pub fn hosted() -> bool {
    host().is_some()
}

/// Hands the page's files to `open`, and tells the page that it can send one.
pub fn listen(open: impl Fn(String, Vec<u8>) + 'static) {
    let Some(host) = host() else { return };
    host.listen(move |message| {
        let Message::Open { name, data } = message else { return };
        // Older releases of the library always give a name.
        let name: Option<String> = name.into();
        let Some(name) = name else {
            failed("a file without a name can't be opened");
            return;
        };
        let FileData::Bytes(array) = &data else {
            failed(&format!("open {name}: send the file as `bytes`"));
            return;
        };
        if data.size() > MAX_OPEN_BYTES {
            failed(&format!("open {name}: the file is too large"));
            return;
        }
        let bytes = array.to_vec();
        BRIDGE.with(|b| {
            if let Some(bridge) = b.borrow_mut().as_mut() {
                bridge.name = Some(name.clone());
            }
        });
        open(name, bytes);
    });
    if let Err(e) = host.post_ready(env!("CARGO_PKG_VERSION"), false) {
        log::error!("couldn't tell the page that the app is ready: {e}");
    }
}

/// Gives the page a file to store. `None` when no page hosts the app: the browser downloads it.
pub fn save(path: &str, bytes: &[u8]) -> Option<Result<(), String>> {
    let host = host()?;
    let name = path.rsplit(['/', '\\']).next().unwrap_or(path).to_string();
    let save_as = BRIDGE.with(|b| b.borrow().as_ref().is_some_and(|bridge| takes_name(&name, bridge.name.as_deref(), bridge.documents)));
    let sent = host.post_save(&name, bytes, None, save_as);
    if sent.is_ok() && save_as {
        BRIDGE.with(|b| {
            if let Some(bridge) = b.borrow_mut().as_mut() {
                bridge.name = Some(name);
            }
        });
    }
    Some(sent)
}

/// Whether the file `name` becomes the document's own: a document format under another name than the document has.
fn takes_name(name: &str, document: Option<&str>, documents: &[&str]) -> bool {
    let is_document = name.rsplit_once('.').is_some_and(|(_, ext)| documents.iter().any(|d| d.eq_ignore_ascii_case(ext)));
    is_document && document.is_none_or(|own| !own.eq_ignore_ascii_case(name))
}

/// Whether there are unsaved changes. The page hears it when that changes.
pub fn dirty(dirty: bool) {
    if let Some(host) = host() {
        host.post_dirty(dirty);
    }
}

/// Tells the page what went wrong.
pub fn failed(error: &str) {
    if let Some(host) = host() {
        log::warn!("{error}");
        let _ = host.post_failed(error, None);
    }
}
