# The Cynitor protocol

Version 1.0.0

How a program follows a Cyphal bus through a Cynitor server: twelve requests over HTTP and a live stream over WebSocket.
A program written to this specification works with every server that keeps to it, whatever the version of Cynitor.

| File | What it has |
|---|---|
| [openapi.yaml](openapi.yaml) | the requests and their answers (OpenAPI 3.1) |
| [asyncapi.yaml](asyncapi.yaml) | the messages of the live stream (AsyncAPI 3.0) |
| this page | the rules that hold for both |

It covers what it takes to monitor a bus, which is what the [MCP server](../mcp_server/README.md) uses. All of it only
reads. Whatever else Cynitor answers serves its dashboard and may change with any release:
[WEBSOCKET_README.md](../WEBSOCKET_README.md) describes that.

The words MUST, MUST NOT, SHOULD and MAY are to be read as BCP 14 (RFC 2119, RFC 8174) has them.

## Versions

The protocol has a version of its own, MAJOR.MINOR.PATCH. A server says in `GET /api/status`, as `protocol_version`, which
one it speaks; Cynitor up to 1.6 says none and is older than this specification.

- MAJOR goes up when something described here is removed or gets another meaning.
- MINOR goes up when something is added, such as a request, a member or a type of event.
- PATCH goes up when only the description changes.

A client MUST ignore the members, the stream messages and the types of event that it does not know. It then works with
every later version of the same MAJOR. It SHOULD say so and stop if MAJOR is another one than it was written for.

## Access

A server MAY want a token. A client then sends `Authorization: Bearer <token>` with every request and when it opens the
stream. A browser cannot do the latter, so a server also takes `?token=<token>` in the stream's URL.

A server MAY have a second token that only monitors. It opens everything described here.

A server refuses the page of another website with `403`, as every site its user visits could otherwise read the bus. Programs
that are no browsers send no `Origin` header and are not concerned.

## Values

- Bodies and stream messages are JSON objects.
- IDs are integers. On Cyphal/CAN v1.0 a node-ID is at most 127, a subject-ID 8191 and a service-ID 511, and a server refuses
  a request for a higher one. Other versions of Cyphal have higher ones, so a client MUST NOT rely on these limits.
- An ID that is the name of a member is text, as JSON has it: `"50"`.
- A member whose name ends in `_unix` is a time in seconds since 1970-01-01 UTC. Other times are text as RFC 3339 has it.
  Both are by the server's clock, which the `Date` header of every answer shows.
- A number that is infinite or not a number is `null`, as JSON has neither.
- The name of a type is just text. A client MAY show it and compare it, and SHOULD NOT take it apart. Today these are names
  of DSDL types, with a version such as `_1_0` or `.1.0`. Only `GET /api/dsdl/type/{full_name}` is about DSDL itself, so types
  described in another way need no other protocol, just one more request.
- Names, texts and values come from the devices on the bus or from the server's users. A client MUST NOT trust them, for
  example as HTML or as instructions to an AI agent.

## Errors

An error has an HTTP status of 400 or more and a body of the type `application/problem+json`, as RFC 9457 has it:

```json
{"type": "about:blank", "title": "Not Found", "status": 404,
 "detail": "No data for subject 1620", "error": "No data for subject 1620"}
```

A client MUST go by the status. `detail` is for people, and its words may change. `error` is the same text again. The body MAY
be something else, or missing, if the server failed or if the error comes from a proxy.

`openapi.yaml` has the errors that a request has of its own. These can come from any:

| Status | Why |
|---|---|
| 400 | A value in the request is not as described |
| 401 | The token is missing or wrong |
| 403 | The request comes from a page of another website, or by a name that is not the server's |
| 500 | The server failed |

## The live stream

It is at `/ws` of the same address. Each message is one JSON object in a text frame.

- From the moment it is open the client gets every message on the bus that the server decodes. It starts with the next one:
  `GET /api/latest/node/{node_id}` has the ones before. The messages on a subject whose type the server does not know do not
  come; `publishers` in `GET /api/nodes` tells that there is such a subject.
- A message with `type` is about the stream, one with `error` says that the server could not use what the client sent, and
  any other is a message from the bus.
- `filter` limits which messages from the bus come. The new filter holds from `filter_updated` on, but for a message that was
  on its way already.
- If the server decodes on demand (`decode_on_demand` in `GET /api/status`), it decodes only the subjects that some client
  watches or a recording takes. A client SHOULD therefore always send `watch` with the subjects whose values it needs. Of
  the others it gets the rate, once a second, in messages with `undecoded`.
- If the client reads too slowly, the server discards the oldest messages that wait for it. It counts them for all clients
  together, in `dropped.clients` of `GET /api/status`. It MAY close the stream of a client that has read nothing for 10
  seconds.
- The stream stays open while the server is connected to no bus, and goes on when it is again.
- While the server replays a recording, its messages come instead, with `replay`. Then come `replay_ended` and the end of the
  stream; the client can open another.
- A server MAY limit how many streams are open at once, and answers `503` to the next one. Cynitor's limit is 64.

## Checking a server

[spec_walk.py](../tests/integration/spec_walk.py) starts Cynitor on its simulated bus and sends every request described here
while the server is idle, connected, decoding on demand, disconnected and replaying. It compares each answer, and each
message of the stream, with the two files. It runs on every change to Cynitor, on Linux and Windows.
