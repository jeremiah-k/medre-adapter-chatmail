# MEDRE bridge configuration examples

Copy-and-edit templates for private MEDRE bridge files. Every file is a
complete multi-adapter configuration in the shape `medre run` accepts:
replace the placeholder hosts, rooms, channels, and conversation IDs with
your own values, then validate the private copy with `medre config check`
and `medre routes plan` before starting the bridge. No file carries secrets
or credentials: supply tokens, keys, and seeds through environment overrides
or the provisioning commands in the [Chatmail setup guide](../docs/setup.md),
which walks the stages that produce real account and chat IDs. The adapter
[README](../README.md) covers installation and the provisioning journey.

The values are illustrative placeholders — placeholder hosts, sample
channel addresses, sample chat IDs — not live endpoints. Chat IDs are local
to a provisioned profile; run discovery against your own profile and
substitute what it reports.

## Choosing an example

Pick the file that names your adapter pair. Multi-adapter files carry one
bidirectional route for every adapter pair in the file; use them as the
reference shape when a bridge spans more than two transports.

## Mesh and off-grid pairs

| File                                                 | Bridge                | Purpose                                         |
| ---------------------------------------------------- | --------------------- | ----------------------------------------------- |
| [meshtastic-chatmail.yaml](meshtastic-chatmail.yaml) | Meshtastic ↔ Chatmail | LoRa mesh radio traffic into a Chatmail profile |
| [meshcore-chatmail.yaml](meshcore-chatmail.yaml)     | MeshCore ↔ Chatmail   | MeshCore radio traffic into a Chatmail profile  |
| [bitchat-chatmail.yaml](bitchat-chatmail.yaml)       | Bitchat ↔ Chatmail    | Bluetooth mesh chat into a Chatmail profile     |
| [lxmf-chatmail.yaml](lxmf-chatmail.yaml)             | LXMF ↔ Chatmail       | Reticulum LXMF traffic into a Chatmail profile  |

## Privacy and FOSS chat pairs

| File                                                   | Bridge                  | Purpose                                  |
| ------------------------------------------------------ | ----------------------- | ---------------------------------------- |
| [matrix-chatmail.yaml](matrix-chatmail.yaml)           | Matrix ↔ Chatmail       | One Matrix room into a Chatmail profile  |
| [chatmail-simplexchat.yaml](chatmail-simplexchat.yaml) | Chatmail ↔ SimpleX Chat | Chatmail relay into a SimpleX Chat group |

## Multi-adapter reference configurations

| File                                                                                                 | Adapters                                        | Purpose                                                   |
| ---------------------------------------------------------------------------------------------------- | ----------------------------------------------- | --------------------------------------------------------- |
| [meshtastic-meshcore-chatmail.yaml](meshtastic-meshcore-chatmail.yaml)                               | Meshtastic, MeshCore, Chatmail                  | Two radio transports into one Chatmail profile            |
| [meshtastic-meshcore-bitchat-chatmail.yaml](meshtastic-meshcore-bitchat-chatmail.yaml)               | Meshtastic, MeshCore, Bitchat, Chatmail         | Complete route graph across two radios and Bitchat        |
| [matrix-meshtastic-meshcore-bitchat-chatmail.yaml](matrix-meshtastic-meshcore-bitchat-chatmail.yaml) | Matrix, Meshtastic, MeshCore, Bitchat, Chatmail | Complete route graph across five transports               |
| [meshtastic-meshcore-bitchat-lxmf-chatmail.yaml](meshtastic-meshcore-bitchat-lxmf-chatmail.yaml)     | Meshtastic, MeshCore, Bitchat, LXMF, Chatmail   | Complete route graph across two radios, Bitchat, and LXMF |

## Transport notes

- Bitchat examples depend on the temporary LitChat 0.2.0 headless backend on
  a Linux host with BlueZ; see the
  [Bitchat adapter README](https://github.com/jeremiah-k/medre-adapter-bitchat).
  Native Witchat support is still in development.
- Matrix examples run with `encryption_mode: plaintext` for simplicity. To
  bridge encrypted rooms, follow the
  [Matrix setup guide](https://github.com/jeremiah-k/medre-adapter-matrix/blob/main/docs/setup.md)
  and switch the mode to `e2ee_required`.
- Files pairing SimpleX Chat set `runtime.adapter_start_timeout_seconds: 120`
  to cover the native session's startup budget; see the
  [SimpleX Chat setup guide](https://github.com/jeremiah-k/medre-adapter-simplexchat/blob/main/docs/setup.md).
- Partner adapter guides:
  [Meshtastic](https://github.com/jeremiah-k/medre-adapter-meshtastic),
  [MeshCore](https://github.com/jeremiah-k/medre-adapter-meshcore),
  [Bitchat](https://github.com/jeremiah-k/medre-adapter-bitchat),
  [LXMF](https://github.com/jeremiah-k/medre-adapter-lxmf),
  [Matrix](https://github.com/jeremiah-k/medre-adapter-matrix),
  [SimpleX Chat](https://github.com/jeremiah-k/medre-adapter-simplexchat).
