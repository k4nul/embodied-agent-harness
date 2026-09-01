# ROS 2 integration

ROS 2 support is optional. Importing `eah` does not require `rclpy`; `RclpyTransport.connect()`
loads ROS modules and returns `DEPENDENCY_UNAVAILABLE` with a clear message when they are absent.
When present, it creates a node, runs a `MultiThreadedExecutor` in a background thread, and bridges
ROS futures/feedback back to the asyncio loop. Shutdown cancels tracked goals, stops the executor,
joins the thread, destroys the node, and shuts down a context it initialized.

Supported trusted binding types are:

- `ros2_service`: mapped request, bounded availability wait, and response
- `ros2_action`: goal accepted/rejected, feedback-to-progress, bounded result wait, active-goal
  tracking, and cancellation
- `ros2_topic_publish`: a trusted static message optionally augmented by mapped high-level args

`argumentMapping` is configuration, not model output. For example, `angle_deg: goal.angle_deg`
places a schema-validated angle into a custom action goal. It does not permit a user to choose a
field path or interface type.

## Mock mapping example

`devices/ros2-example.yaml` is intentionally disabled and names semantic demo interfaces rather
than abusing unrelated standard interfaces:

```text
eah_demo_interfaces/srv/GetState
  ---
  string state_json

eah_demo_interfaces/srv/SetLed
  bool state
  ---
  bool success
  string message

eah_demo_interfaces/action/SetServoAngle
  float32 angle_deg
  ---
  bool success
  float32 final_angle_deg
  ---
  float32 percent
  float32 current_angle_deg
```

This repository does not build or claim installation of that application-specific interface
package. CI instead uses `FakeRos2Transport`, which implements the exact mapping semantics and
tests services, action acceptance/rejection, feedback, results, cancellation, the separate stop
publish, and shutdown. A deployment must supply interfaces matching its controller and update the
disabled example before enabling it.

## Stop behavior

For an active action, `cancel` requests goal cancellation and also invokes the independently
configured stop binding. `stop_all` attempts cancellation for every tracked goal and then invokes
that binding. E-Stop does both and latches gateway adapter state. Cancellation acceptance is not
proof of physical standstill: the robot controller must implement a high-priority drive-inhibit or
equivalent local stop.

ROS middleware, Python, and the gateway are not safety-rated or hard-real-time. The robot's own
controller must enforce limits and E-Stop independently.
