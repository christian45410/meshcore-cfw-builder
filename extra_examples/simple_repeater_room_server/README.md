# Repeater + Room Server hybrid

One node that is both a MeshCore **repeater** and a **room server**. It has two
identities: the repeater (`_main`) and the room (`_room`, created on first boot).
Each one shows up as its own contact. The room advertises as
`<node name> [Room]`, a few seconds after every repeater advert.

## Where the code comes from

These files are MeshCore's `examples/simple_repeater` at tag
`room-server-v1.19.0` (commit `7969170`). The room server is added from
`examples/simple_room_server` at the same tag. Every change to the upstream
repeater files is marked `HYBRID`, so the room support can be re-applied to a
newer repeater:

1. Copy the new upstream `examples/simple_repeater/*` over these files.
2. Re-apply each `HYBRID` change. Most of the room code is in the block at the
   end of `MyMesh.cpp`.

## How it works

- **Receiving.** The mesh core only accepts packets for `self_id`. In
  `onRecvPacket`, a packet that has reached its destination and decrypts with
  the room's keys is handled with `self_id` temporarily set to the room. Such
  packets are consumed, never forwarded, so the room's hash never ends up in a
  forwarded path.
- **Separate client lists.** The repeater and the room keep separate client
  lists (`acl`, `room_acl`), because the shared secret with a client differs
  per identity.
- **Room client list is not saved.** `room_acl` is kept in memory only, so room
  users log in again after a reboot. Posts are also kept in memory only, as in
  the upstream room server.
- **Passwords.**

  | Password | Repeater | Room |
  |---|---|---|
  | Admin (`ADMIN_PASSWORD`) | admin | admin |
  | Room / guest (`ROOM_PASSWORD`) | guest | read-write |

- **CLI.** `room.post <text>` posts to the room as the room itself.

## Build

The builder adds this env to a board's variant `platformio.ini`. It is based on
the board's own repeater env, so it keeps the board's display and other
settings:

```ini
[env:<Board>_repeater_room_hybrid]
extends = env:<Board>_repeater
build_flags = ${env:<Board>_repeater.build_flags}
  -D ROOM_PASSWORD='"hello"'
build_src_filter = ${env:<Board>_repeater.build_src_filter}
  -<../examples/simple_repeater>
  +<../examples/simple_repeater_room_server>
```
