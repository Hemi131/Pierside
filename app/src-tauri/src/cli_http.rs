//! The client's side of a connection to Pierside's own engine (cli_pipe.rs), followed closely enough
//! to change the two requests that carry folders of Windows (cli_paths.rs). Only client -> engine is
//! read; the answers are copied. Everything else goes on byte for byte, streamed, and from the moment
//! a connection stops being plain HTTP/1.1 (exec, attach, BuildKit's session), or can't be followed,
//! all of it does.

use crate::cli_paths::{create, Create};
use std::future::Future;
use std::io::Result;
use tokio::io::{copy, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};

/// A request's head beyond this isn't followed (dockerd itself refuses more than 1 MB).
const MAX_HEAD: usize = 1024 * 1024;
/// A create request beyond this goes on as it is.
const MAX_CREATE: usize = 16 * 1024 * 1024;
const READ: usize = 64 * 1024;

enum Head {
    /// Not all of it yet.
    More,
    /// Not a request, or one after which the connection isn't HTTP/1.1 any more.
    Raw,
    Request { len: usize, body: Body, create: Option<Create> },
}

#[derive(Clone, Copy)]
enum Body {
    Sized(u64),
    Chunked,
}

/// Copy the client's bytes to the engine until the client ends its side (the first read of 0: with a
/// message-mode pipe the next one would wait until the client is gone). `translate` gets a create
/// request's body and gives the one to send instead, or None to leave it.
pub async fn forward<R, W, T, F>(r: &mut R, w: &mut W, translate: T) -> Result<()>
where
    R: AsyncRead + Unpin,
    W: AsyncWrite + Unpin,
    T: Fn(Create, Vec<u8>) -> F,
    F: Future<Output = Option<Vec<u8>>>,
{
    // Read and not sent yet.
    let mut buf: Vec<u8> = Vec::new();
    loop {
        let (len, body, create) = match head(&buf) {
            Head::More => {
                if !fill(r, &mut buf).await? {
                    return send(w, &buf).await;
                }
                continue;
            }
            Head::Raw => {
                send(w, &buf).await?;
                drop(buf);
                copy(r, w).await?;
                return Ok(());
            }
            Head::Request { len, body, create } => (len, body, create),
        };
        let mut chunks = Chunks::default();
        // How much of `buf` is this request.
        let mut at = len;
        if let Some(what) = create {
            let mut plain = Vec::new();
            let whole = loop {
                let whole = match body {
                    // Never more than `buf` holds: the next request may follow.
                    Body::Sized(n) => {
                        at = buf.len().min(len + n as usize);
                        at == len + n as usize
                    }
                    Body::Chunked => {
                        let Some(n) = chunks.read(&buf[at..], Some(&mut plain)) else { break false };
                        at += n;
                        chunks.done()
                    }
                };
                if at > len + MAX_CREATE {
                    break false;
                }
                if whole {
                    break true;
                }
                if !fill(r, &mut buf).await? {
                    return send(w, &buf).await;
                }
            };
            if whole {
                if matches!(body, Body::Sized(_)) {
                    plain = buf[len..at].to_vec();
                }
                match translate(what, plain).await {
                    Some(new) => {
                        let mut req = with_length(&buf[..len], new.len());
                        req.extend_from_slice(&new);
                        send(w, &req).await?;
                    }
                    None => send(w, &buf[..at]).await?,
                }
                buf.drain(..at);
                continue;
            }
        }
        // The rest of the request as it comes.
        match body {
            Body::Sized(n) => {
                let held = ((buf.len() - len) as u64).min(n);
                send(w, &buf[..len + held as usize]).await?;
                buf.drain(..len + held as usize);
                let left = n - held;
                if left > 0 && copy(&mut (&mut *r).take(left), w).await? < left {
                    return Ok(());
                }
            }
            Body::Chunked => loop {
                let Some(n) = chunks.read(&buf[at..], None) else {
                    // Not chunks: the engine will say so.
                    send(w, &buf).await?;
                    copy(r, w).await?;
                    return Ok(());
                };
                at += n;
                send(w, &buf[..at]).await?;
                buf.drain(..at);
                at = 0;
                if chunks.done() {
                    break;
                }
                if !fill(r, &mut buf).await? {
                    return Ok(());
                }
            },
        }
    }
}

/// More from the client; false at its end.
async fn fill<R: AsyncRead + Unpin>(r: &mut R, buf: &mut Vec<u8>) -> Result<bool> {
    buf.reserve(READ);
    Ok(r.read_buf(buf).await? > 0)
}

/// Flushed: the engine may have to answer before the client sends more.
async fn send<W: AsyncWrite + Unpin>(w: &mut W, b: &[u8]) -> Result<()> {
    w.write_all(b).await?;
    w.flush().await
}

/// Whether `b` begins like a request, as far as it goes. Said at the first byte that doesn't fit, so
/// what someone types into a container isn't held back until the end of a line.
fn begins_a_request(b: &[u8]) -> bool {
    ["GET /", "HEAD /", "POST /", "PUT /", "DELETE /", "PATCH /", "OPTIONS /"].iter().any(|m| {
        let n = b.len().min(m.len());
        b[..n] == m.as_bytes()[..n]
    })
}

fn head(b: &[u8]) -> Head {
    if b.is_empty() {
        return Head::More;
    }
    if !begins_a_request(b) {
        return Head::Raw;
    }
    let mut headers = [httparse::EMPTY_HEADER; 256];
    let mut req = httparse::Request::new(&mut headers);
    let len = match req.parse(b) {
        Ok(httparse::Status::Complete(n)) => n,
        Ok(httparse::Status::Partial) if b.len() <= MAX_HEAD => return Head::More,
        _ => return Head::Raw,
    };
    let target = req.path.unwrap_or("");
    let mut body = Body::Sized(0);
    let mut expects = false;
    for h in req.headers.iter() {
        let value = std::str::from_utf8(h.value).unwrap_or("").trim();
        if h.name.eq_ignore_ascii_case("upgrade") {
            return Head::Raw;
        } else if h.name.eq_ignore_ascii_case("transfer-encoding") {
            if !value.eq_ignore_ascii_case("chunked") {
                return Head::Raw;
            }
            body = Body::Chunked;
        } else if h.name.eq_ignore_ascii_case("content-length") {
            let Ok(n) = value.parse::<u64>() else { return Head::Raw };
            if !matches!(body, Body::Chunked) {
                body = Body::Sized(n);
            }
        } else if h.name.eq_ignore_ascii_case("expect") {
            expects = true;
        }
    }
    let post = req.method == Some("POST");
    // An attach takes the connection over even when the client didn't ask with Upgrade.
    if post && target.split('?').next().is_some_and(|p| p.ends_with("/attach")) {
        return Head::Raw;
    }
    // Held back, a client that waits for "100 Continue" would wait for good.
    let fits = !matches!(body, Body::Sized(n) if n > MAX_CREATE as u64);
    let create = if post && fits && !expects { create(target) } else { None };
    Head::Request { len, body, create }
}

/// The request's head for a body of `n` bytes.
fn with_length(head: &[u8], n: usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(head.len() + 32);
    for (i, line) in head.split_inclusive(|b| *b == b'\n').enumerate() {
        let name = line.split(|b| *b == b':').next().unwrap_or(line);
        let framing = ["content-length", "transfer-encoding", "trailer"].iter().any(|h| name.eq_ignore_ascii_case(h.as_bytes()));
        let last = matches!(line, b"\r\n" | b"\n");
        if i == 0 || (!framing && !last) {
            out.extend_from_slice(line);
        }
    }
    out.extend_from_slice(format!("Content-Length: {n}\r\n\r\n").as_bytes());
    out
}

/// Where a chunked body ends, over any number of reads.
#[derive(Default)]
struct Chunks {
    at: Chunk,
    line: Vec<u8>,
}

#[derive(Default, PartialEq)]
enum Chunk {
    #[default]
    Size,
    Data(u64),
    /// The end of line after a chunk's data.
    Gap,
    /// After the last chunk: headers, if any, up to an empty line.
    Trailer,
    Done,
}

impl Chunks {
    fn done(&self) -> bool {
        self.at == Chunk::Done
    }

    /// Take what belongs to the body from the front of `b`, the data also into `data`: how much it
    /// was. None: this isn't a chunked body.
    fn read(&mut self, b: &[u8], mut data: Option<&mut Vec<u8>>) -> Option<usize> {
        let mut i = 0;
        while i < b.len() && self.at != Chunk::Done {
            if let Chunk::Data(left) = self.at {
                let n = left.min((b.len() - i) as u64) as usize;
                if let Some(d) = data.as_deref_mut() {
                    d.extend_from_slice(&b[i..i + n]);
                }
                i += n;
                self.at = if left == n as u64 { Chunk::Gap } else { Chunk::Data(left - n as u64) };
                continue;
            }
            self.line.push(b[i]);
            i += 1;
            if self.line.len() > READ {
                return None;
            }
            if self.line.last() != Some(&b'\n') {
                continue;
            }
            let empty = matches!(self.line[..], [b'\n'] | [b'\r', b'\n']);
            self.at = match self.at {
                Chunk::Size => match httparse::parse_chunk_size(&self.line) {
                    Ok(httparse::Status::Complete((_, 0))) => Chunk::Trailer,
                    Ok(httparse::Status::Complete((_, n))) => Chunk::Data(n),
                    _ => return None,
                },
                Chunk::Gap if empty => Chunk::Size,
                Chunk::Gap => return None,
                _ if empty => Chunk::Done,
                _ => Chunk::Trailer,
            };
            self.line.clear();
        }
        Some(i)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli_paths::rewrite;
    use std::time::Duration;

    const BODY: &str = r#"{"HostConfig":{"Binds":["C:\\a:/d"]}}"#;
    const NEW: &str = r#"{"HostConfig":{"Binds":["/mnt/c/a:/d"]}}"#;

    fn sized(target: &str, body: &str) -> String {
        format!("POST {target} HTTP/1.1\r\nHost: docker\r\nContent-Length: {}\r\nX-After: 1\r\n\r\n{body}", body.len())
    }

    fn sent(target: &str, body: &str) -> String {
        format!("POST {target} HTTP/1.1\r\nHost: docker\r\nX-After: 1\r\nContent-Length: {}\r\n\r\n{body}", body.len())
    }

    fn chunked(target: &str, parts: &[&str], end: &str) -> String {
        let chunks: String = parts.iter().map(|p| format!("{:x};ext=1\r\n{p}\r\n", p.len())).collect();
        format!("POST {target} HTTP/1.1\r\nHost: docker\r\ntransfer-encoding: chunked\r\nX-After: 1\r\n\r\n{chunks}0\r\n{end}\r\n")
    }

    fn block_on<F: Future>(f: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(f)
    }

    /// What the engine gets when the client's bytes come in these pieces and then end.
    async fn through(pieces: &[&[u8]]) -> Vec<u8> {
        let (mut client, mut near) = tokio::io::duplex(1 << 22);
        let (mut far, mut engine) = tokio::io::duplex(1 << 26);
        let feed = async {
            for p in pieces {
                client.write_all(p).await.unwrap();
                tokio::task::yield_now().await;
            }
            client.shutdown().await.unwrap();
        };
        let relay = async {
            forward(&mut near, &mut far, |what, b| async move { rewrite(what, &b, "pierside-engine", &|_| true) }).await.unwrap();
            drop(far);
        };
        let mut out = Vec::new();
        let (_, _, r) = tokio::join!(feed, relay, engine.read_to_end(&mut out));
        r.unwrap();
        out
    }

    /// `input` whole, cut in two at every byte, and byte by byte.
    fn check(input: &str, want: &str) {
        let b = input.as_bytes();
        block_on(async {
            for cut in 0..=b.len() {
                let got = through(&[&b[..cut], &b[cut..]]).await;
                assert_eq!(String::from_utf8_lossy(&got), want, "cut at {cut}");
            }
            let bytes: Vec<&[u8]> = b.chunks(1).collect();
            assert_eq!(String::from_utf8_lossy(&through(&bytes).await), want, "byte by byte");
        });
    }

    #[test]
    fn creates_on_one_connection() {
        let ping = "HEAD /_ping HTTP/1.1\r\nHost: docker\r\n\r\n";
        let c = "/v1.52/containers/create?name=x";
        let vol = r#"{"DriverOpts":{"device":"C:\\v","o":"bind"}}"#;
        let vol_new = r#"{"DriverOpts":{"device":"/mnt/c/v","o":"bind"}}"#;
        check(
            &[ping, &sized(c, BODY), ping, &sized("/volumes/create", vol), &sized(c, BODY)].concat(),
            &[ping, &sent(c, NEW), ping, &sent("/volumes/create", vol_new), &sent(c, NEW)].concat(),
        );
    }

    #[test]
    fn chunked_bodies() {
        let c = "/v1.52/containers/create";
        let load = chunked("/v1.52/images/load", &["POST /containers/create HTTP/1.1\r\n\r\n", "\r\n0\r\n\r\n"], "X-Trailer: a\r\n");
        let (a, b) = BODY.split_at(20);
        check(&[load.clone(), chunked(c, &[a, b], ""), sized(c, BODY)].concat(), &[load, sent(c, NEW), sent(c, NEW)].concat());
    }

    #[test]
    fn unchanged_to_the_byte() {
        let c = "/v1.52/containers/create";
        let plain = r#"{ "HostConfig": {"Binds": ["/srv:/d"] } }"#;
        let same = [
            sized(c, plain),
            chunked(c, &[plain], ""),
            sized(c, "not json"),
            // Only a POST, only these two; and one that waits for the engine's go-ahead.
            sized("/v1.52/networks/create", BODY),
            sized(c, BODY).replace("POST", "PUT"),
            sized(c, BODY).replace("X-After: 1", "Expect: 100-continue"),
        ]
        .concat();
        check(&same, &same);
    }

    #[test]
    fn raw_after_an_upgrade() {
        let after = sized("/v1.52/containers/create", BODY);
        for first in [
            "POST /v1.52/exec/1/start HTTP/1.1\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nContent-Length: 2\r\n\r\n{}",
            "POST /v1.52/containers/1/attach?stream=1 HTTP/1.1\r\nHost: docker\r\n\r\n",
            "POST /grpc HTTP/1.1\r\nUpgrade: h2c\r\n\r\nPRI * HTTP/2.0\r\n\r\n",
            // Not HTTP at all, or not a request any more.
            "PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
            "POST /exec/1/start HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}ls -l\n",
            "POST /x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n",
            "POST /x HTTP/1.1\r\nTransfer-Encoding: gzip, chunked\r\n\r\n",
        ] {
            let all = format!("{first}{after}");
            check(&all, &all);
        }
    }

    #[test]
    fn a_client_that_ends_early() {
        let whole = sized("/v1.52/containers/create", BODY);
        let chunks = chunked("/v1.52/containers/create", &[BODY], "");
        for r in [&whole, &chunks] {
            for n in 0..r.len() {
                let got = block_on(through(&[&r.as_bytes()[..n]]));
                assert_eq!(String::from_utf8_lossy(&got), r[..n], "after {n}");
            }
        }
    }

    #[test]
    fn large_ones() {
        block_on(async {
            let c = "/v1.52/containers/create";
            // A large body on the way, then a create.
            let load = sized("/v1.52/images/load", &"x".repeat(300_000));
            let input = format!("{load}{}", sized(c, BODY));
            assert_eq!(through(&[input.as_bytes()]).await, format!("{load}{}", sent(c, NEW)).into_bytes());
            // A create too large to hold, sized and chunked: on its way untranslated, the next one is.
            let big = format!(r#"{{"HostConfig":{{"Binds":["C:\\a:/d"]}},"x":"{}"}}"#, "y".repeat(MAX_CREATE + READ));
            for first in [sized(c, &big), chunked(c, &[&big], "")] {
                let got = through(&[format!("{first}{}", sized(c, BODY)).as_bytes()]).await;
                assert!(got == format!("{first}{}", sent(c, NEW)).into_bytes(), "a large create");
            }
            // A head that never ends.
            let endless = format!("GET / HTTP/1.1\r\nA: {}", "h".repeat(MAX_HEAD + READ));
            assert!(through(&[endless.as_bytes()]).await == endless.as_bytes());
        });
    }

    /// What is typed into a container reaches it before the line ends, and a request's answer isn't
    /// waited for with bytes in hand.
    #[test]
    fn nothing_is_held_back() {
        block_on(async {
            let (mut client, mut near) = tokio::io::duplex(1024);
            let (mut far, mut engine) = tokio::io::duplex(1024);
            tokio::spawn(async move { forward(&mut near, &mut far, |_, _| async { None }).await });
            let start = "POST /exec/1/start HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}";
            for piece in [start, "l", "s"] {
                client.write_all(piece.as_bytes()).await.unwrap();
                let mut got = vec![0; piece.len()];
                tokio::time::timeout(Duration::from_secs(5), engine.read_exact(&mut got)).await.expect("held back").unwrap();
                assert_eq!(got, piece.as_bytes());
            }
        });
    }
}
