// SPDX-License-Identifier: AGPL-3.0-or-later
#pragma once
#include "ssh.hpp"

namespace bridge {
class ControlClient;
// RPC worker only; explicit consent, bounded regular ZIP and a verified receipt.
// Public uploads use the supplied HTTPS origin without a node or account token.
Json submit_feedback(const Profile& profile, const Json& params, ControlClient* control = nullptr);
}
