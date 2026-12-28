---
kind: upgrade-guide
description: "The real robot console requires motion configuration and cancels its own tasks on disconnect."
---
# Real console motion configuration

English | [中文](guide.zh.md)

## Change

The Steward real console adds DeepSeek operator conversations and parameterized navigation and lift tools. The agent directly calls registered tools; `run_code` is unavailable. Custom robot JSON files must include navigation credential references and lift device settings. Disconnecting the console now cancels its own running tasks before releasing connections; it previously only released observation subscriptions. The existing workstation `ego-real` launcher remains separate.

The default profile reuses the VeOmni server on TCP port 8003 or starts one if needed, including in `--no-actuation` mode. The server stays running when the console exits. Use the WAM device controls to stop or restart it while idle.

The `load_arms_position` tool now keeps gripper targets unchanged by default. It previously restored both recorded openings. The default `speed_percent` changes from 100 to 80, and the maximum drops from 200 to 100.

## Migration

1. Add `navigation.username`, `navigation.password_env`, and `lift.port`, `lift.motor_id`, `lift.serial_timeout_s` to each robot configuration, following the [deployment example](../../../../steward/src/steward/ego/real/console/configs/agilex-cobot-magic.json). Keep the password in the named environment variable, outside version control.
2. Install the Python `real` extra. From the repository root run `STEWARD_REAL_HOME="$PWD/steward/var/dsh/ego-real-console" steward/scripts/setup-real-ego-profile.sh` to initialize the console's isolated DSH home. The [console entry point](../../../../steward/src/steward/ego/real/console/__main__.py) accepts `DEEPSEEK_API_KEY` or `--key-file` for conversations.
3. Set `wam.adapter` to `veomni-script` and `wam.client_script` to the absolute path of `piper_client.sh`. Reserve port 8003 for WAM and configure `wam.server.script`, `wam.server.python` and `wam.server.port` as in the deployment example. Install `lsof` on Linux. Omit `wam.server` to keep managing the server and client port separately.
4. Check the prompts and chunk limits in `factory-wam-operation` against the deployed model. After warmup, verify the WAM device shows the configured port and is online.
5. Start with `--no-actuation`, load the configuration and send a read-only request to `ego_state`. Verify the cameras, conversation and returned limits before starting without that flag for operator-directed motion. `home` is an explicit physical downward movement; loading a configuration does not home the lift.
6. To restore recorded gripper openings, pass `follow_gripper=true` to `load_arms_position`. Remove explicit speeds above 100 or choose an integer from 1 to 100. Verify `follow_gripper` and `speed_percent` in the tool result.
