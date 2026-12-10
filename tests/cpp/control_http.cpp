// SPDX-License-Identifier: AGPL-3.0-or-later
#include "../../bridge/control_client.hpp"
#include "../../bridge/profile_exchange.hpp"
#include <fstream>
#include <iostream>
#include <iterator>

int main(int argc, char **argv) {
  if (argc != 3 && argc != 4)
    return 2;
  std::ifstream file(argv[2], std::ios::binary);
  const std::string ca{std::istreambuf_iterator<char>{file}, {}};
  try {
    if (argc == 4) {
      std::ifstream identity(argv[3]);
      auto profile = bridge::Profile::from_json(bridge::Json::parse(identity));
      bridge::ControlClient client(profile);
      // A committed mutation stays successful when delivery polling fails.
      for (const auto &operation : {"request", "state", "state"}) {
        const auto state =
            client.social({{"operation", operation}, {"target", "friend"}});
        if (state.at("friends") != bridge::Json::array({"friend"}))
          return 4;
      }
      return 0;
    }
    for (int i = 0; i != 2; ++i) {
      const auto value =
          bridge::https_json(argv[1], "/v1/probe", {{"sequence", i}},
                             i == 0 ? "test-token" : "", ca);
      if (value.at("sequence") != i)
        return 3;
    }
  } catch (const std::exception &error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
