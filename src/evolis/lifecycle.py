"""Install, inspect and unregister the components of the dedicated Evolis profile."""

from ast import literal_eval
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Callable

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from .profile import DEFAULT_PROFILE, OWNER, OWNER_FILE, PLUGIN_ID, is_managed, validate_managed_name

PERMISSION = "allow_gateway_injection"
PLUGIN_RECEIPT = '.evolis-version.json'
PAYLOAD = Path(__file__).with_name("_plugin")
FILES = ("plugin.yaml", "workflow.py", "workspace.py", "run_store.py", "session_binding.py",
         "checkout.py", "task_tools.py", "run_events.py", "git_experiment.py", "continuation.py",
         "await_tool.py", "external_await.py", "external_wake_cli.py", "dashboard_wake.py", "profile.py", "clarify.py", "multica_intake.py", "multica_integration.py", "github_delivery.py",
         "development_delivery.py", "builtin_development.py", "development_entry.py", "project_context.py",
         "builtin_pipeline.py", "builtin_collaboration.py", "builtin_math_paper.py", "math_workflow.py",
         "math_pdf_candidate.py", "math_role_dispatch.py", "math_git_identity.py", "release_promotion.py", "release_policy.py", "trajectory.py",
         "trajectory_business.py", "trajectory_hermes.py", "trajectory_multica.py", "__init__.py")
# Published 0.2.11 plugin files (exact LF and CRLF bytes).
POLA104_PARENT_PAYLOAD = {
    'checkout.py': ('c388c02d2a949ac83808dbd773512a456e7f4d3ac3bd79e2d78fc12775a6ab42', 'e82c6b9b3b3dea4be10fcb27f0aa9cd8514a034bcb14d6001846237488412749'),
    'session_binding.py': ('59809c6a10ec6804129cd35e7f13d94b8072462a6cd5bad906115de6d96d417c', '8afd3a6f5db760bbcd1200a12725c7097104fe0cde0519402c84ee009c1a96f4'),
    'task_tools.py': ('f1d48296e5c8c091892d0e005a4a393a8dc7e3ed0bc9c08a325335af9e7ecd02', '1bb73488b00cb0ce173beba55f7ea21339484b098bfbf8ea44e21c651199589f'),
    '__init__.py': ('daded157955d0794da193086dc437bfa356c71b3321bc7f0e4d80f2e5cf535fa', '9b4a4c473e9ee93411773f3f15c845e1b7dd242540e55e7bd32a0d022072bee2'),
    'builtin_collaboration.py': ('559b416b6ba6f78d0393a6a3d12bef3cd97e43c92b112f1cbdebfa9696af4d24', 'bde1496d98ab939e8f1e05046e3f2d0e20c515522cf2cdd92c3af4b51369a3c6'),
    'development_delivery.py': ('c9a557305a45c3abbff286eb268c574a07edbd5905835b436d79e9835a80c076', '13eefff0354077f75cb8d791286aa4bde23192d56e7cd2a0e3b1a45f56186bb3'),
    'github_delivery.py': ('b1a96f2b2567c643b9ba60fb25e36ef80028ebbdcb4e55870ae94f5cb23ccf9e', '5b7190901f906f738dfed13ac58b5bfd6b25d920806d921783a185f9e603ec55'),
    'math_role_dispatch.py': ('b430baba5e5a4dc46bc70c4278ed7442c86944782ac87e5807d2361d65133908', '8f1fab790c854ebcbe96b2811e1b6b24d623100ac9a159d551deca711aedb53a'),
    'trajectory.py': ('3abbddb9958a806ed891ac6a5381f20596322b615d50464361ce47c2754f2812', '02442e71094d6a33bd5f53496614fce6cb433075d57500da028137fcae5dac49'),
    'trajectory_business.py': ('681cd214b1b179905327a35fb9cee44cb9667cf7548a40b71d9b8ab8d1a9e134', '6c7b753bcd539ea4984c91f2e826d5fb6d61bf796331b47f7b4af4e6e302705e'),
    'trajectory_hermes.py': ('525c1ca0e9b90080a399c967d661dde93ac7f2f7e276950570023fec60f66c88', 'b308f23b3770019915f9b2429aa42bdc1cd890e9fe28f10daee56528ef6fdc7a'),
}
# Files changed by release promotion; exact LF and CRLF of the 0.2.11 baseline.
PROMOTE_0211_PAYLOAD = {
    '__init__.py': {'daded157955d0794da193086dc437bfa356c71b3321bc7f0e4d80f2e5cf535fa',
                   '9b4a4c473e9ee93411773f3f15c845e1b7dd242540e55e7bd32a0d022072bee2'},
    'session_binding.py': {'59809c6a10ec6804129cd35e7f13d94b8072462a6cd5bad906115de6d96d417c',
                           '8afd3a6f5db760bbcd1200a12725c7097104fe0cde0519402c84ee009c1a96f4'},
    'checkout.py': {'c388c02d2a949ac83808dbd773512a456e7f4d3ac3bd79e2d78fc12775a6ab42',
                    'e82c6b9b3b3dea4be10fcb27f0aa9cd8514a034bcb14d6001846237488412749'},
    'task_tools.py': {'f1d48296e5c8c091892d0e005a4a393a8dc7e3ed0bc9c08a325335af9e7ecd02',
                      '1bb73488b00cb0ce173beba55f7ea21339484b098bfbf8ea44e21c651199589f'},
    'clarify.py': {'524df0c08a078ef1a0bf2da9c4c58ef1c2c42d6e495bce2b1febc02a80094893',
                   '9dadd43f6b4c68ccf0e2fbad5e2a88e8c22db3b28d533d0a0e5eddf92bde4ffe'},
}
# Exact installed payloads from 0.2.9 and the POLA-102 #59 heat-test
# tag 0.2.9.20261129035734.cb3 (a0a2aa6), LF and CRLF.
POLA_102_BASE_PAYLOAD = {
    '__init__.py': {
        "6da4d89917642482c824f515aec1c9bdc25f9d61e6c297dbb0fff16002a52d01",
        "2df110114f0b5fb9c3f906a07475ad40ec855e7685920f3515247952f3d5806e",
        "0a34e9dc366a7c3b1c93ea9465e986d9713783690b300575685715f48e4ee1fb",
        "869eda9538c75f5d96a2476c088302e33a31ca175b8a3a7239d5b9cc2822f4db",
    },
    'session_binding.py': {
        "c2dfc2ea962f0a3cd04d5be4a051deb480a576a6b939b70682db26b388262d6c",
        "45e0ca47c66b1f59ae69c414200d0b8fad695f33d906b43ec755a19e0f96a743",
    },
    'task_tools.py': {
        "5fbfecdff064942906f18326ac546c34855b7fec03b2b3f7d660764e48aab4ef",
        "dbf8df2ce99c50e3a8581af762e1f50fb2cdddf998336944976c9dc1225efb49",
    },
    'run_store.py': {
        "39b3c111dfbd7d9b9d34f1204fd70635207d52c76fb86f52d4689bc73d9c9190",
        "bb97b4cc68b1efdc6c449f3c8eea18a8e2ef5b49b627724a3f0029c54709c7f4",
    },
    'continuation.py': {
        "04091ddfd60ead2b60b88a96fc5aefa39a9dcc3f630f2455d08c48bf0c1ecc74",
        "08049053c22c684099d12f2f20bccd96635ccbaf4111e86d0b577afdb36ef44a",
    },
    'external_await.py': {
        "55b08f831af3bc5bfcf48b579eb5117027fd63aa3d51a24cf9a3cbde8afbd232",
        "8ed705143524ab4bda5569782eca73a6355e081a5d6be8809b990736f2ce740a",
        "f026d1fc21037353f11970d25d0d63b429606a8c430289632183c8a291cea077",
        "f56afaf8381d837f28b08d63c76d54da16a4f47896af73784a0b910e50eb8ac1",
    },
    'math_role_dispatch.py': {
        "fcf95655d6ef3b6c4647ef82dbf320c4f45a81fe1501e25a2b28e9bf23cb3aac",
        "cf68f7e1e9c92175ad7d2a8cf3b6566fd6019c403041f7c5f4c6ae99673d1805",
        "dc714f83a235374ca8b73748f4f9c69074738d010d76b3d91a919462f7f2fce6",
        "b494d1e82fe96fc8b5c8d90c657bbe73ecfe854b7b03e8c3349a4939e2c5a329",
    },
    'math_workflow.py': {
        "fbaaee047ca14160cf6d4fc8c230a42152955baa720a67aaacdb5c6ddbc6bb19",
        "2e9bfc4a328a61987297772b9a672a0188f476d494cdeca443c855d682238392",
        "65d520491d93d42575d19d8a6cb298062e8de47d5df7feb8c939d53e4dea47e1",
        "7f24c01eb878cb4264e72bbe1c112e7659d98cffd53e56deacbf6493bbbb49c4",
    },
}

# Exact prior installer payloads; never upgrade an edited or foreign entry.
LEGACY_PAYLOAD = {
    # Identical shipped Multica transport in 0.2.6 and 0.2.7 (LF and CRLF).
    "multica_integration.py": {"6f444221cfad3db34be82ab05a4ef8eb46e6458a88d758cf9d344e18d2a4ffdd",
                               "99d5129f9d7c914bd8d9242103ec1835f2f4111b5bd0bd87ed3417499fa44192"},
    "github_delivery.py": {"36b99eeacb6c4742ac183d9fa8eb492f6a70a610007e7606d07a1b226e9cdb48", "fcdb02f9886353da13663726e9ea885e4da76c82110dceeb857731d3429952f2",
                         "cbbd23aa806d4aa6137e2da5199e527a62860181c9229c33351c0d85a22fb49b"},
    "multica_intake.py": {"8aa05af0a68984bf6451e40b82dda0326476ce59dd3bffcd1658505b8ede156a",
                         "845069bca96806dc4e798730a2e88db1bd19fc3c21dea8f507a595351b718784",
                         "98b16074a8897e32e4c222b5d26c3384199e1e3c4d5e33f9dede48ff0a7007ca",
                          "5b6b5b9040ce5a0caf49eebb70241b6b113f4dca3fc740c56d847138da54cd06",
                          "8782dd339f2d691d779c26f9b6395941fb392af6be12387dc815d0250a247fe0",
                          "8229496b001ee3795d791f2f5f68cccec93e7c2eaef4b3258c3c92a625dc6edc"},
    "git_experiment.py": {"2656f179b3928451775c09552a75fa21f709cee1bc39525f41abf06e2a8e6d8f"},
    "checkout.py": {"9a48d22c0d0748a623802664b62a7255ee37d9e5aa3100539a1fb132668197a8",
                    "3ea88f61c9fd3b558c4bfcf5846e270789348a185a7c18434fa7fabf5560db06",
                    "01a94f9e1e2c484bc6f99f7a253d9e9c4bcc28062f634c5d8d10028763a7e24c",
                    "94e76ff3a5371d29adc6cc541006778fd3d2f80f53e7022f642c16ed78f58e31",
                    "e2cbfb293a722a61fcb82a44792c28ae92e3f08451598f9a6a63e88751cb0800",
                    "d27435d061496d7e81dba66dd526f6929e311d7156912e94d92206f1dd9bf1e4",
                    "5ac17e8bf51f305493bea81ec7999e6ab51afa03b0873aafe125ec275e08ad62",
                    "2e3025592a5374380e24def119bd6f9cd04727dfa957639d17b078555768a9a0",
                    "b40dfa09042b515212855b1842cac426db8f931d3ed191db627d97e856675331"},
    "external_await.py": {"4b3d31b81df0d9949f0bf3d0a56d1f535b9e44328b560bf2f5ca3771d7cebb14"},
    "clarify.py": {"737a043b7f7a7713e4b4be37e9210829348ef79aba37cbc2021eb8042fbf0972"},
    "continuation.py": {"8016dfba39e02d2c0d342935939090e3257042df2fa7e090bb4f5cd80b2df6d5", "59ce11b5c6d789ee70815a0bec962a749cd0da1abcf7c0f0e26ef3ac671e3d72",
                         "6d0c69a8e022f335784878a8ebe562732f91a98eb4f1ecc62d73e6fa4bd3fb1e",
                        "d06c6229b1bce5bc85f3619f44bdbb8205db751814b50ed3e966a6e57e48f0fe",
                        "ca841f1a5a657d90bf51dc79a6d1b26972d51618e3f7c01e781dca840e9979e7",
                        "8de5b5414991e8178bf846d530cab47ca179df34ac414ec692423956828228b3"},
    "run_events.py": {"578c7813bb154c9479e1946d42406d690206e626852be576fea54d89d4434d13",
                      "ea2d6b2bcfea81b79f70823ea5568166b1c699790d148a70e6e11f424ce85439"},
    "task_tools.py": {"2e4d6223349d0793e2d400c8607869feb268af8db5b00bc37de5f3bfa692e188",
                     "57901fd6f0965d901a083801beb0d9c74d108ab44b7dd378c642b851754df1e3",
                     "97eaf07ace40253cdd1c78f8bdfd58579d5d55b89dae9928693591013bd48317",
                         "7b524e57f8d43e1c2f37777aa26cb1fe94d07a8d40cedc704065b8048cbad8f0",
                      "baa51a70db2a99108e105d75f85be9f3eeeedfa85cc8569e1e809b3a2ec6b84c",
                      "3ff22b6fff234d9e7d83526f1b5dc9ad75388add394ba8efb5c0d365b829872b",
                      "6cecd0f9e547139a6bfcf491379a2632d63b0e495e0c9e8282fa2bf45e935694",
                      "c0d887a2e472f06652cb21d95271412f6a1bbc28a62787ee3ba56f91b5a98b6b",
                      "68b3c2a8c210c4f8cffbe48fcb2393d6648b21f2ba2d0de7e1785d89a13f74fd",
                      "2af37689cdf3e05929e29b993c0288476919f029938529fcd31b1474b958fc7e"},
    "workflow.py": {"f029ef3a8138e531daa1c43fd48950145dba2e43efce519d339861ea6f62958c",
                    "77bfbd7efe1cd59b34dc0cb54c46fa132f2d34a14d71a254d1be61cd072753b7",
                    "194704eeb94077e9acc081a6a69e4d907cab263b00750e3ebd53573e7935d664",
                    "2e7499e16b1ce62037882e0a90e78cfdc264525e2064f50e04a5fff35acc5a9b",
                    "8bdb485ddc55cde6ed84be6beb2fd848f3516fd1fe8b090bbad57783327d2c71",
                    "b955711416946662bb9a0bd443e9db65301cfeb8c38b6adfae5b479a786274dc",
                    "d6966a1abc10d81e1d333fdf7f7516e20d517c5e419bf4a24d7006e5d04d7954"},
    "run_store.py": {"611d27a80268d9e93a217d6f211725e7f3bff930981fca3cab27967df4999e3c",
                     "8c12a981d8f95d208e48bbc71f3450e5db9c4ce31fda9a5dcbd8462589323d94",
                     "67fac4d08ed04a6cf747648e9188b9cba3150d4a82e0c7aa6000016475847f3a",
                     "2e3b5cb4fe37dd28e033dcde53f967da2c48fd70376e884b01381b79cabfd8c8",
                     "d170819b447b4708940958112a5d4f47e4b671c08db934806e6649eee89f8394",
                     "d66c5557a3e2a00693fb943a0442e2601656bf5099b57146521e5bb5e15e72c8",
                     "d66c5557a3e2a00693fb943a0442e2601656bf5099b57146521e5bb5e15e72c8",
                     "6408b684a6e560009a3c47f6392e4418084574a799e6851a49674900ec6ea088",
                     "a0ffd8dab99ab155912caf43bd14d164088197d8e8b1415df73d53fc7b3be8ae",
                     "76ee8f38dc90e1a91320058af8c0d130d58f879a709266c06bd8ef308559226b",
                     "3dba4e7ab062cf8d18e2fad04a811e608b8c4b4ab2a4e1b0ebf7144ad20741e4",
                     "773d693de8ba940811e88f1c7d7699ebc6552a5b3eeab4d1e4572e8798fd33c5",
                     "e66c1dbcf111a14ca59449d76c53bc50ffaeec42ad60910e09a411594cf791a2"},
    "session_binding.py": {"b7e40d25d1edaa696eaaf39dcc65e0fcff48efa1ea20c99438084502d134dde5",
                           "c39c8d32a9d55526dc855ccda01ecf1b1bf42c69bd2cbb10624a99c361d2a1eb",
                           "8aa1be304dba071dff48bb5bd6d73ba28ff6b5d3878f10793567b3ae343f350c",
                           "4aeee34bd4d4a580bd75864af6069ab48ab726cb15143527d24f5f938e527703",
                           "50480c413cc7003d99b696d24505759ec28fdbe902865000578c5c68a37b0f1e",
                           "984eb204791d7c017e595f2dbaf4d5efc8dd29212bbaab93471b9ba75c13e779",
                           "3c819d2998c793d946c9204ad9f169fb2c1aa043da98ecf026bc3797bb88ce85",
                           "10287253ed1c7c78f789f89bc8ac426d18cc096c5ec07df73cf70e34c864d9bb",
                           "67614203c97def387c3bfa60dfe9c4ae046bb78650a69613d0b4bd7dff174dae",
                           "925a23eb5d66f65bb7204a2e282b7276ef615a3328c659ad59c2174b9d62b943",
                           "d299c6d3bcb613d003b7119a8a512b3b3493def56fde821168bea8094b4d6f09",
                           "f13832f3af2ceb864a0ba5efd9c4694d6e727fea745e42935e1cef43c8368a6b",
                           "fe210ad11d4be833249efaaeb2a8417985d223caeaae00ecb0a0d3bd93a0ea8f"},
    "__init__.py": {"9567d24f2f1d8d2c1b1ec3b1d58226df8d2ccd95fe76edd0e748148e00e146ed",
                     "4251c740753d03cc62bfaa69b96cc2d323617bab8b866e50fbf0c74a7bb01a44",
                     "131fddcb4707c0a20dea51cb515e482a0e91cc972799e88844bd377c5cd475ba",
                     "b00672d9574b27a46700ceaad1c4e29899693b2387d4ad8380b36ce24b540c89",
                         "65928dd31dd2e84af9ef1c357c629e5627e2a2671264f23799ed7d61742e5f9c",
                    "a111a6543fd0b508e2c79a2671bb8af1e5775bfd4409b2f50dd7c6145133c7b7",
                    "5b1c205d5a218229528f29a2169e3462bf97e9963c79dbf6fe4818d6a8bc8fd1",
                    "deb2c15305f6d9f91f0478981fa78b0dfc331d866ba51d6829ec61c98ec736b3",
                    "8c4b0bb89496fee831dc05564ef88c5529b1a0fb989fe734d1ea3517fe17cd27",
                    "211e32a4af636e7ad165776e2364f39582d00ee234a5b8bb839e185fffc2ed8f",
                    "c4c06ffee30842e1d8553b145409375234b5eb0d1daac382f12d588bfc46f9ea",
                    "54d79323a4fa17dec0fd9a51321ef8f7cbbc9e67234ce7d5b7015ffed0ebe814",
                    "38698b2c023fffc9f08bd4b53e5f31c1ec73942e7343f24ebeed8074a989a22c",
                    "5dedd5faf80659faae61662891993c1a07aee39eaa49cbcba9cf0f61e3d8a6ef",
                    "19a77aad9834d981aa91e027a2899dfe44fe92297941f9d27a0e3e86f43eeea4",
                    "7babb9e9c331824efbaa873f0ea0c227838beb5afb174b78366b3960cef2ca90",
                    "8d84c7c889fcfdf89233af36aebc50e9317956bb1d93692a057ec6d286faea1e",
                    "c772272bc7c6ef26306853951b298efe56595606dc88339d392713f934e23082",
                    "f57885d9f8bcb1eb629d681da6f85ded571761243841b9ea029660e1ca84c4b5",
                    "f5929c9ff8162b125a6d09f2be9f4581c82183c88072eca70ffde903677f8bdb",
                    "fd8117306f938fb54502245c23e36a3cad0e03378fdfa6307f974462cc9296e3",
                    # PR12 plugin entry shipped on main at 1127d7032838.
                    "7bfb99c31f404966eab5fcb439293d7b3e8fdc0784d08fdac82b7beb7da24985",
                    "c8e7e5eb3191e3fbc2b203e4a5076f1abc165948cb7480320fdc16ed454ff8ae",
                    "64fe18d6f2153066f6256c8d3c910956373a76abf84d97a569a95df9b1b8ed79",
                    "afb387d849318cba88907549be08cdd37f08a8b5428510882a78080c9bc6f4cd",
                    "8962ba28da3b4d4cb5c80b162d0343906270039d6f0aa1a55a722613077cb023",
                    "56737a902cd78036091d65441fedd3ddfa7030b68908d3c5827ec6baa5aa5438",
                    "a8b1252f3462b0020c2fd55441ee0e0216f2a74b9c73d0f9d826b0c29800ee0f",
                    "b96970bd9991ca7435edbc0cc18584b778ba60f918f7c92084d04e7b52eb8b72"},
    "plugin.yaml": {"7e91464d91a9c81ba520834caf62fbf92c0ffbbeeb92c2a622d7d214c8e67474",
                    "efbcfe20bebebcdd8e9f9c035e3abc1dd03b47de23b8dfb2f6d5bdd4c323cf98"},
}
# Exact Windows checkout bytes of the owned blobs in 0.2.20261127134645.eba
# (340e83597e1c), computed from Git's LF bytes, not from an installed profile.
RELEASE_CRLF = {
    "plugin.yaml": "ab0583b6d345d2a4eccf219c5be5a26e8b7fa9c7039e716d94b753f39498a93a",
    "workflow.py": "44b254ec5f75095f5edba695beda61021039dddf8fdbf95f1d4a6a3e44622d19",
    "workspace.py": "391bf3ab50b400e1e793c312b4e81b1b760937ec02f846edebeac1ab4283f719",
    "run_store.py": "a7cfb002319a9b2824d4a91ee1ad24387a1a197213263bf7cdff691897405725",
    "session_binding.py": "78b041e1b245579a0d15dcbe85523d08fa8fba4ebdc9c3631f9c6dcacbe37a18",
    "checkout.py": "80734ed42ac00600c94ec7b1f2107aab13c6407dd1cef393e7d08187a9cd742d",
    "task_tools.py": "230d9c0a074e3c742174b1181a3bc536aeacf755a06aa717bed9ef331853d72b",
    "run_events.py": "1300fb30eb9be9e6a79fda81c486455eebcb2ee1de056b5a83e2f513b2a404b8",
    "git_experiment.py": "83802c27fea1e6f9128f8d97bf4c70d939dca8902cfa3e134d83197007077998",
    "continuation.py": "68b5c65d161873b65ddcbfc303dc209429f2d1435bb4ef8cafdbbc1f1679f4e3",
    "await_tool.py": "1269ef06468d4239c4b91b97191e399c83708234c71040f5882ddf56bd5b7387",
    "external_await.py": "cd0ce4a198290b7f5e070ca8a2156ac978891a992e8a6db5274d881cd4e188e7",
    "clarify.py": "4c8cdb7ce137b5a1982eebfa4e26ebaacef23a16abba2ef83a2f7d84cfc12152",
    "multica_intake.py": "0c429329e6e90ebad7dcc089ac85d1211f05431d6476cf0c62008f61ef4dca43",
    "github_delivery.py": "2f2ec37755996a1124f9b7c0b5461ba4d61ac2c5ab79b54893e98aefd8987d39",
    "development_delivery.py": "9aad37953d8b07f073f4aa25f757cf278c2348d3be81c9b7a2a448551dba49b5",
    "__init__.py": "9709b386c9e523f6a89c50459e506a50f04ffa12ed5d103872ff281bcb0bae14",
}
DATA = ("workflow", "evolis", "evolis/runs", "evolis/evidence")


# POLA-87 Draft #41 was used as an install source before this upgrade.
DRAFT41_PAYLOAD = {
    'checkout.py': {"1addd457b19e225bc1d715136405c1bd1939ae5ed1276814f0ae4d15c696c08a",
                  "a1391b8f610e53bf549f37b6e5bb479087ca80b6a24921e579aabc6acd66e798"},
    'clarify.py': {"787efb44a771be0835e05e2c64a7286ca383ab4857ed4ad22f4cb93100ab47ed",
                  "4c8cdb7ce137b5a1982eebfa4e26ebaacef23a16abba2ef83a2f7d84cfc12152"},
    'continuation.py': {"ca2e831ed3167b6819a2068e657b01fe527f98af3df3577350c852f9330f1f26",
                  "68b5c65d161873b65ddcbfc303dc209429f2d1435bb4ef8cafdbbc1f1679f4e3"},
    'external_await.py': {"5323487feaaa5f835ff577777e46769f8084d6b2ae13c6d115ba3f5957d98776",
                  "cd0ce4a198290b7f5e070ca8a2156ac978891a992e8a6db5274d881cd4e188e7"},
    'github_delivery.py': {"c31592bc81e4d7b6953c9fee4706b936ebf92c3df532bb5494d0b5eb380e3b0a",
                  "2f2ec37755996a1124f9b7c0b5461ba4d61ac2c5ab79b54893e98aefd8987d39"},
    'multica_intake.py': {"06e7eed1405b136c170e55b10cfbb1529ddb78bc9543a85b631dc772ee7ace1a",
                  "0c429329e6e90ebad7dcc089ac85d1211f05431d6476cf0c62008f61ef4dca43"},
    'session_binding.py': {"f422a059d0a3e601e56eac8162993df845f8a5c64be7c7e7243ea0af4b03e004",
                  "78b041e1b245579a0d15dcbe85523d08fa8fba4ebdc9c3631f9c6dcacbe37a18"},
    'task_tools.py': {"69e4b01077940c8abcec69b4c7684fde9dbde6f893344115465d8b7b0ecced12",
                  "c10366f5aadc49418f3900579186d2838a9b9ca44b82eaf7524bd977f9105367"},
    '__init__.py': {"7c155bd447e0e93eba5955c4adf6e24e978afdd1f2c40593e3423067ab7f0f85",
                  "9709b386c9e523f6a89c50459e506a50f04ffa12ed5d103872ff281bcb0bae14"},
}

# Exact bytes from the published 0.2.4 preview.
PREVIEW_024_PAYLOAD = {
    '__init__.py': (
        '9567d24f2f1d8d2c1b1ec3b1d58226df8d2ccd95fe76edd0e748148e00e146ed',
        '98de7977b9e86f9ecd0f02f2cf3e4e2af1922f8067f6a70e596e481d3939d2ad',
    ),
    'builtin_collaboration.py': (
        'b494f1cbab108275ff914988c18f847453f8bc57e87d82a4955e17b86971bbcc',
        'd0b1d99c7abfd07d7a7bd21fda41dfec68e5cd97898274077e3fdbecbdad7233',
    ),
    'builtin_development.py': (
        'e46a53d823721a45dfc836196d7bcbbf982fa3c2c67a3375905ede196c9c4706',
        'e6420b46050ad976e6130c2e8cee632d719d436c028ac5f0d83b795cb5b3cab3',
    ),
    'builtin_pipeline.py': (
        '327c73096e584b61e34b7c61e2c47e4902e5bbf4ef36af8e37810f26db06f53e',
        '76a7cbf6786fa8bf6158717828d4e7460ed907c2d1c2f0b50203fd861964c4da',
    ),
    'clarify.py': (
        '017be4af1c27d8911f8ae90f77d51ff734535385f561ec4251fd93c8e91dfab7',
        '068e2f7094e9c85fad14ce64fab391fd42091d8eeb674bf254b9cc3a7a418f14',
    ),
    'development_delivery.py': (
        '9aad37953d8b07f073f4aa25f757cf278c2348d3be81c9b7a2a448551dba49b5',
        'c23ccf045d7daff3f90089d49f0d32b466e2177b6ae35dd1fec97896b25e0f1f',
    ),
    'development_entry.py': (
        'a2ee2e02fc681c6b94ca0395d1302c819df88488a7fe702361264aebf7efb3b8',
        'b95dc9ffc458382145cf37d345a3a7ff866302500f46eddd01f7a0ebd7c527b0',
    ),
    'github_delivery.py': (
        '0781f8c69cecd6dd1f84348ca0c37c7ffc95aae8e4d3ffc6213ac0c9fec68117',
        'ad44e77ca5b2173ccd360be1527ed3d561d600371a27fe6e50836e5064e3ec88',
    ),
    'multica_intake.py': (
        '3af35329f5dd85db5fef19abfd5ee216e2845a92afb7fc5fd4715f1b1be0e171',
        '972a6ff0b8126fb275eb5ca501c0bcc8069c9ae9c56f98d2e623ad0266687c48',
    ),
    'run_store.py': (
        '611d27a80268d9e93a217d6f211725e7f3bff930981fca3cab27967df4999e3c',
        'a7cfb002319a9b2824d4a91ee1ad24387a1a197213263bf7cdff691897405725',
    ),
    'session_binding.py': (
        '565fe73f2d504fa83040dd5eaa17419ef3305729c34fcfa98e2d7340e5e4ba21',
        '5c20ced0394b1b3e0a304b9507eb877bf80ce727600d3766c00f5544a9c00d7c',
    ),
    'task_tools.py': (
        '334dcbbd8bf2a14f2661eea6c8679d1573a437e02644a4b4c1581a7f4fb69f45',
        'b00eff0a024aecad31f47c8dfdd236d9e99aa9c7f2628a659ae33e010d18c0fc',
    ),
    'workspace.py': (
        '391bf3ab50b400e1e793c312b4e81b1b760937ec02f846edebeac1ab4283f719',
        '4f4c6b1a5ddecfc1c28df60018db75dd4a2a95278051d17e3cb6bfb634e91676',
    ),
}

# Exact bytes from the first distributed POLA-94 Draft (30c3149).
POLA94_PREVIEW_PAYLOAD = {
    '__init__.py': (
        'a190a92e0924459d8e2860050e79a686682e97b3c4af8da5da20b645f215fe28',
        'd7bf83fc2ea3e9eb5516a668147aa8d3fc6ed6b93e56225bc68ad4f1a7b7973a',
    ),
    'run_store.py': (
        '611d27a80268d9e93a217d6f211725e7f3bff930981fca3cab27967df4999e3c',
        'a7cfb002319a9b2824d4a91ee1ad24387a1a197213263bf7cdff691897405725',
    ),
    'session_binding.py': (
        '5c156f909c754608774d0af5a9d1a8fb7d5738bf0e7f5962b6e2ac5475c7776c',
        '9bb2fcbc7b52486227f01b30e6f3b17c7d0c0cd0e2c0d9e1ac61119787273e05',
    ),
}

# Exact LF/CRLF bytes of changed payloads from 0.2.5 and the POLA-94 hot-test tag.
PROMOTION_PARENT_PAYLOAD = {
    '__init__.py': (
        '131fddcb4707c0a20dea51cb515e482a0e91cc972799e88844bd377c5cd475ba',
        '323a491516ce61054fcb14e8b9687b805e2e54e7a5f7711c37679ebc0d8b073e',
        '4251c740753d03cc62bfaa69b96cc2d323617bab8b866e50fbf0c74a7bb01a44',
        '95782d947a823adcd7cc77ff58654e40dcba650230ae60df110680ea592bbff5',
    ),
    'builtin_collaboration.py': (
        'b494f1cbab108275ff914988c18f847453f8bc57e87d82a4955e17b86971bbcc',
        'd0b1d99c7abfd07d7a7bd21fda41dfec68e5cd97898274077e3fdbecbdad7233',
    ),
    'builtin_development.py': (
        'e46a53d823721a45dfc836196d7bcbbf982fa3c2c67a3375905ede196c9c4706',
        'e6420b46050ad976e6130c2e8cee632d719d436c028ac5f0d83b795cb5b3cab3',
    ),
    'builtin_pipeline.py': (
        '5cc227a9ea7e41fd0c1076a0df9b0d4ac164e2d0cdbb5538407f06cf97b5a7e0',
        '621e3b900005332c76123f64f8569574c4d9fcb711794395e66789e11c980baf',
        '996c8fd3ccbce76732bf2633ea7babf259b84f3c27ad4bab29de130317b0a919',
        'bfb3fd3d13a66b16e5a3ce1d9d03e052ea2163aeae9121fb0aacb6a6f859c1c8',
    ),
    'clarify.py': (
        '017be4af1c27d8911f8ae90f77d51ff734535385f561ec4251fd93c8e91dfab7',
        '068e2f7094e9c85fad14ce64fab391fd42091d8eeb674bf254b9cc3a7a418f14',
    ),
    'development_delivery.py': (
        '9aad37953d8b07f073f4aa25f757cf278c2348d3be81c9b7a2a448551dba49b5',
        'c23ccf045d7daff3f90089d49f0d32b466e2177b6ae35dd1fec97896b25e0f1f',
    ),
    'development_entry.py': (
        'a2ee2e02fc681c6b94ca0395d1302c819df88488a7fe702361264aebf7efb3b8',
        'b95dc9ffc458382145cf37d345a3a7ff866302500f46eddd01f7a0ebd7c527b0',
    ),
    'github_delivery.py': (
        '0781f8c69cecd6dd1f84348ca0c37c7ffc95aae8e4d3ffc6213ac0c9fec68117',
        'ad44e77ca5b2173ccd360be1527ed3d561d600371a27fe6e50836e5064e3ec88',
    ),
    'multica_intake.py': (
        '3af35329f5dd85db5fef19abfd5ee216e2845a92afb7fc5fd4715f1b1be0e171',
        '972a6ff0b8126fb275eb5ca501c0bcc8069c9ae9c56f98d2e623ad0266687c48',
    ),
    'run_store.py': (
        '11f44edabd16f59d32fd52e6495071bcb6516680157c2694c65fab65a6f9fee1',
        '67fac4d08ed04a6cf747648e9188b9cba3150d4a82e0c7aa6000016475847f3a',
        '8571e9405c0c91d79cb0b4528a117b6a305b0363dd2276c6ad26f2a33ed49620',
        '8c12a981d8f95d208e48bbc71f3450e5db9c4ce31fda9a5dcbd8462589323d94',
    ),
    'session_binding.py': (
        '5e0169f486057a3993dc4ddf2902c2453b957e6dc0a3aadd8b8cfe49b32b4b84',
        '90fb4c6366ba640b4bcb109c53e30e7fb7a6c3998ee0c61a8b737d5563d238cb',
        'df57f83bac539dc97f6e1c1b71da0662bc875cc022af881fceba8219f81fa8c0',
        'fa05a52adc43d0753de555e15d19a6e369283afb5ec9e94225ddd08a72173937',
    ),
    'task_tools.py': (
        '334dcbbd8bf2a14f2661eea6c8679d1573a437e02644a4b4c1581a7f4fb69f45',
        'b00eff0a024aecad31f47c8dfdd236d9e99aa9c7f2628a659ae33e010d18c0fc',
    ),
    'workspace.py': (
        '391bf3ab50b400e1e793c312b4e81b1b760937ec02f846edebeac1ab4283f719',
        '4f4c6b1a5ddecfc1c28df60018db75dd4a2a95278051d17e3cb6bfb634e91676',
    ),
}


# Exact LF and CRLF blobs from 0.2.6 (d620fcb2d0f9) for files changed by trajectory integration.
PREVIEW_026_TRAJECTORY_PAYLOAD = {
    'run_store.py': (
        '8268703a763d8ef2e4f9235b2ed0a41b14b3c6fb82abaf6db57258929a1bf2d9',
        '144c558342c4cc38c935ed19df6044cff4d345f9a8a9f18573d25eb88e634948',
    ),
    '__init__.py': (
        '72dce3d317d2b571e01585d67a703d5347733fefd6894cc4f194e7e90bad50db',
        '777962fcb14bc247f259d60fcc4763c294949e3628b987cb9e7a0619c5de49af',
    ),
}


# Exact shipped LF/CRLF inputs from 0.2.7 (unchanged since 0.2.6 except the entry).
PREVIEW_027_INTAKE_PAYLOAD = {
    '__init__.py': (
        '2e6ef30ab72360cf20245ed7dbc40da8a5866e915e82efcc7aff40b46030f8b9',
        '486e9c76e5a2a925680a7ee60ad670e062badcffbdc4e48d427286ad03cb5e37',
    ),
    'builtin_pipeline.py': (
        'b9c35c4f8ce5f577ba19bdd874d1e1c7d527906187b0643c09da130c71fe86fd',
        'c6f375a9336e9dca0ca2adae99bd9e39660fc2def6b570499fe5653f060e0000',
    ),
    'checkout.py': (
        'a0f15ee3dc1236475213cf29d37c084cd73c74ea23d11a0f1742d65c6a497519',
        '2acb9c4976fdc4b5183e7aaf143a273eb11893219d2f7ebedc7461591ca4483e',
    ),
    'development_entry.py': (
        'fb350e935b25a048ed98b7be7db1f19ecdd69458e61a450bc575bbca77eed862',
        '6823b3e1b73fffde6a2dc88e0f925c89ad19326e206a4635bb427c696ded079e',
    ),
    'multica_intake.py': (
        'c024ddb4490bf6dea98197f1a939060c8b155eccf2dce1155e0b88d12336e19f',
        'e2a9e5cf1528d5d7902f4058f37d6f5422e18db420c8866ea9e978202d8e3bbe',
    ),
    'session_binding.py': (
        '31862eac8765be082e70667c33d583ddee3f20196e9391a92c82aee554357c29',
        '7c4a1feacb73ecdf55de1b5faf87d288a3214892288d340862efe9b90c0fdb87',
    ),
    'task_tools.py': (
        '27f8243a06b80c5a4cdfddade538437e7e52e2d8972049b219f3d9d861ec6f31',
        'fb7e251ed68c23d115a164fab1769bd1df208ebf6efa39f59f16cbb9a9e30a65',
    ),
    'workspace.py': (
        '6c61bf4d1fce1155003c769df2b56bcdbc0262652322652b2075cd12d0bd4c33',
        '592a274bb08132b8a1e042e69a5659e507b518a5f2bd44ff3c3e222d79a3eee7',
    ),
}


def payload_bytes(name):
    directory = PAYLOAD if name in ("plugin.yaml", "__init__.py") else PAYLOAD.parent
    return (directory / name).read_bytes()


# Exact LF/CRLF forms of the 0.2.7 preview and POLA-92 heat payloads.
MATH_PAPER_PARENT_PAYLOAD = {
    'builtin_collaboration.py': (
        '862f93e24071b5f0d5eb06beb888f8d38c1c067024ca653b9ac633f8e5d1f26a',
        'cf6740ee144275e02475343b3f59ea6c59ba8f49ed64b78235025f60e9c0f0e6',
    ),
    'builtin_development.py': (
        'b726eaa4db6d8485366a381b749e332684ee097ad8cac04a2f7f3142ea1ba648',
        '3feff1c1caffd65cec4d7f3efe260a4c91d94fc751e1e19eae2cea87941c2ea1',
    ),
    'checkout.py': (
        'a0f15ee3dc1236475213cf29d37c084cd73c74ea23d11a0f1742d65c6a497519',
        '2acb9c4976fdc4b5183e7aaf143a273eb11893219d2f7ebedc7461591ca4483e',
        'fce261f18f9f588dbe243b41a43aea730636f983e26a5e86432e1713c78b99fa',
        '2d6368e854b2aff408f08af1228a9cf8aca9aca86fe1250375e0030f1fe8ea15',
    ),
    'task_tools.py': (
        '27f8243a06b80c5a4cdfddade538437e7e52e2d8972049b219f3d9d861ec6f31',
        'fb7e251ed68c23d115a164fab1769bd1df208ebf6efa39f59f16cbb9a9e30a65',
        '75014828d70004e43b5b95085f3d9b2a251cacf694531aad18c3d61e725f0060',
        '2f239679a0d7df22b9dcbc3440f9c3b43b637842b6b88c8c7e0a76043fa7b718',
    ),
}


# Exact LF/CRLF hashes of changed payloads from the POLA-96 heat and 0.2.8 preview.
POLA96_PROMOTION_PAYLOAD = {
    'checkout.py': (
        '91ea9238d0c62e202ec505b3e4228a42bcbc8d788057fba0e6239a8962149ace',
        'c07aea76f587f3b44b0edd41395fb4da2e1479a8d95588d2ddafb6df97fa6ff8',
        '03ec4a9215d9c59ab656462b054cd621629163ab52c775e2b84727823f80c99b',
        'a27ef7a62072d8f8e630e965416cc8b5e682ad868f7e82c70561564aadafb0c1',
    ),
    'task_tools.py': (
        'a991d6b0b85b9afe26e7ea84807a39bf771c52e8c7b220e247acf3e032cd9771',
        '27cf19da6cdfef9cf63a5d02902020b2d1bce386737dbee69d4b1b89e7506bae',
    ),
}


# Exact LF/CRLF bytes from 0.2.12 (08e8471) and POLA-99 heat (535eb2c).
POLA99_UPGRADE_PAYLOAD = {
    '__init__.py': (
        '27f43930496cff08a14fb30fb4750728d87f1f2bd5d018c4ce8c23962307bfcf',
        'b61ce0ddf3416703c90352b7fb7275103da27c88b93fa6694976f94bb007de80',
        'c44153cbc00652396cd05a793baf495cfd92eaac11740c5476dcbba25e42b1ca',
        'eedce7290dc3df9b48d5604419b676027ea2acd4fd50e9f0ad76bd23a5fb78be',
    ),
    'checkout.py': (
        '0203f6519f8d4c90f6d570931428a1b42d8c8371b885ba79a274c8a8eca953cc',
        '03e4760cff3ed2160ec7e2e63f51eff2e6c017d877fe69897f401bed2ab49b99',
        'd0bfb371e5c216eed5b0ea809335051ec2789094888983339150e6bfc04cf555',
        'f17d06cf63505aa06686a5b4113b4bc304e22a253cac846b650bc5cafa89f434',
    ),
    'continuation.py': (
        '17f339a871490b41ffbe94a69a205dbc42bb8b25060d995a923f2bb8d4de71df',
        '9791f1121b7b43e692fd963c30de690016db73fc66759a6ce1fa454a4f438b43',
    ),
    'development_entry.py': (
        '6f8d4d74d62d1d59188ee4192a611ec89140844ab674f5368d4c309ee915e6be',
        'cb9730a8a8d68103317b985aab0df27e5f76cc0c78d3f7a5b5b8383c76331f85',
    ),
    'external_await.py': (
        '0ce9dc90e2bbcb1929f714b6cdd9f44ac4152b853ee41efe893be3c7f0b811b7',
        '2fd048f27805d0ba9e450294df58a5de96889759f1b49b5d056bc6b162998b12',
        '3cf4f97915609fe98602340e8d1dcc49c901de6ced80124d2dc92a0ab26ae7c5',
        '4d404bf6b31aaf665e1d8a6065d8746b13c41e2907a8b827933bcd87aea7e79b',
    ),
    'multica_intake.py': (
        'a18af844970313a3edf495947c319029095a4e331eedb99230d8650131b1d7cf',
        'ebe0bd0e4359fba8d1d81a01d599eef3a715d9810d2d3d119d66c86d8f15ad28',
    ),
    'run_store.py': (
        '4863c9d49a2256f2161cc6c5a5c9ca6015a4bdd0bcf5c04b261c4ddef7c603a7',
        '93256b83f87b2cf05ffd7ed07d4ea508a8bd746a6e5c079e950cd9171948f76e',
        'bb435758b50776c35d24459526c176fba7d4ad8cea5f26d112ebcb0407e03d15',
        'eb047a74296ec0e7dbf93353b0130bd5374f0dec0435f4ca9564f518d62392ce',
    ),
    'session_binding.py': (
        '23eb6cdde684095a998133c8b32117c4366cbeebb6013da191fed9022f6791d2',
        'ae56aecef24efde576ae74aee05bb4b46b1998915d9639a3683113dd7a715618',
        'e00957464fc670766663a8d5d42e2b208fa37b0eb9d13c1cec85b76bddb4277e',
        'f4250866ee00c068492d6e6c58431812e36dd4e41ffd255ac8ca1293c4e75b1f',
    ),
}

# Exact LF and CRLF plugin bytes from develop 0.2.12 (08e8471) and
# the original POLA-104 heat release 0.2.11.20261129082045.702 (c7cd6af).
POLA104_UPGRADE_PAYLOAD = {
    '__init__.py': (
        'c44153cbc00652396cd05a793baf495cfd92eaac11740c5476dcbba25e42b1ca',
        'eedce7290dc3df9b48d5604419b676027ea2acd4fd50e9f0ad76bd23a5fb78be',
        '9c344ee0221bd1145fda9c8e555038a2adc60ceccfd80c248c28d6ca074a1796',
        'd8982bda79efed4f6c9478ea3682e106e39e544c03b08d30957031c5eec3e531',
    ),
    'checkout.py': (
        '0203f6519f8d4c90f6d570931428a1b42d8c8371b885ba79a274c8a8eca953cc',
        'd0bfb371e5c216eed5b0ea809335051ec2789094888983339150e6bfc04cf555',
        'd2f889f285053618828b7b6208a633e0d42611bf49a24c4ab0da5a8292c6d391',
        '711388ed5b412b95aaea4bee0c8143d82f45e68a67b087371ad74ff781606b56',
    ),
    'session_binding.py': (
        '23eb6cdde684095a998133c8b32117c4366cbeebb6013da191fed9022f6791d2',
        'ae56aecef24efde576ae74aee05bb4b46b1998915d9639a3683113dd7a715618',
        '9386c9f6ae55cc6c2ff53c77109f938243bd823f89aa9d91cadaee1f76956ad9',
        'b8185f27138a8efafc14458b92b988e2f74e0f84650ca109894ae8bdfd3bda1e',
    ),
    'task_tools.py': (
        '6780b50227f46a36d078f18317de221f4b5a823e5441a86e7dfbe1031fb4188a',
        '6f71418db7a701fb54f7dd32cec3a984650c064d95133ebd219099b7b9c61923',
        '40902a6c3556a6ae65719d40fb12b1e911457f2bf49f18b6c78d87c51e01f2f4',
        'f8c83cccc828a497629bb22c06dedcfa6cb123217b8600b13dc4116768e1c6a0',
    ),
}


# Exact missing LF/CRLF variants from develop 0.2.13 (cab6383) and corrective heat (0beb8af).
POLA99_PROMOTION_PARENT_PAYLOAD = {
    '__init__.py': (
        '40630e543276c1f35490c547e47ffe25e2d5741006563270b8c16feb1b9e1e36',
        '8fc6353f1dd9c4d34891e7e4d41d5b797b47d8a7f0393dc27916ac382fcb525e',
        'ccac466f3a976d5b45da0fdf39a70301b1b0c3ecaff9d75e5d74f4965bd7a0aa',
        'd8d8b14852904177cdafba928041a89a1c2ecbfb85f43522ca5027c464477816',
    ),
    'checkout.py': (
        '24a2e1d1e5f468a161e0c9c9f51b14f8e909bcbb0c5be52d91066b85f8d2f39e',
        '4604289ab81ce47d2249b651970d00bf7906258bfe6f8c328f9490e80fc413c6',
        '9d66f941a62855bc6b10dc2ebfbddce9e6d1257686abffda5489c9e6cd868079',
        'fb20319cee6ffbde6301430c85bc67a428c8ee45a19eb257746f46b5a264ba0a',
    ),
    'session_binding.py': (
        '54e029f4c1e59cb1bdc3fafff5d070b08d6150469afea9db9b070521e3ad4b65',
        '5d5c9e6e2fad953df24b190b7b407a1ba1df235dcdc0421f9f4f05f906adb242',
        'b73dd6572b53c3d71724ea5991776f62bc9bae8285485ec54f019a133ee88581',
        'd299c19e6780ec498e7c1854014e3f37eecfaf8ef97376ef6906b9614aa80273',
    ),
}


POLA_100_BASE_PAYLOAD = {
   'workspace.py': ('f1a2ddf4d958eb3e493b1b9bb3d83da728df3c9d6601a723c8888b7e3340b36d', '8ff388eeb12db25297090034e5d8b73e6e68dffc94da6a9cd317de4e8092bfc5'),
   'development_entry.py': ('cb9730a8a8d68103317b985aab0df27e5f76cc0c78d3f7a5b5b8383c76331f85', '6f8d4d74d62d1d59188ee4192a611ec89140844ab674f5368d4c309ee915e6be'),
   'session_binding.py': ('59809c6a10ec6804129cd35e7f13d94b8072462a6cd5bad906115de6d96d417c', '8afd3a6f5db760bbcd1200a12725c7097104fe0cde0519402c84ee009c1a96f4'),
   'github_delivery.py': ('b1a96f2b2567c643b9ba60fb25e36ef80028ebbdcb4e55870ae94f5cb23ccf9e', '5b7190901f906f738dfed13ac58b5bfd6b25d920806d921783a185f9e603ec55'),
   'builtin_pipeline.py': ('5cf62033779e3941e7bbb59f67ec9d75b5fc6745337cef66cd4f7a24a27eb1fd', 'd7c32cc86f1143e0b06fd670ab0f4b2f965854ee04ba5e8d2f559f3f50d1aa64'),
   'builtin_math_paper.py': ('00ada09ba8d8b822bb2b44892a2fe97407a044c69a1e36d3c0e47824d3a2b9ce', '602b591f521eb9480fdd4f6f513ba880cc7f33f68624e74c81474891353f4590'),
   'math_role_dispatch.py': ('b430baba5e5a4dc46bc70c4278ed7442c86944782ac87e5807d2361d65133908', '8f1fab790c854ebcbe96b2811e1b6b24d623100ac9a159d551deca711aedb53a'),
}


def payload_state(name: str, installed: bytes, current: bytes, receipt=None) -> str:
    # Recognize the current build across checkout styles without accepting mixed
    # EOL, bare CR, or any edits. Never normalize an unknown legacy file to hash it.
    lf, crlf = sorted((installed, current), key=len)
    if installed == current or (b"\r" not in lf and lf.replace(b"\n", b"\r\n") == crlf):
        return "current"
    if receipt is not None:
        lf = _uniform_lf(installed)
        if lf is not None and sha256(lf).hexdigest() == receipt['files'].get(name):
            return "legacy"
        return "foreign"
    digest = sha256(installed).hexdigest()
    if (digest == RELEASE_CRLF.get(name) or digest in LEGACY_PAYLOAD.get(name, ())
            or digest in PROMOTE_0211_PAYLOAD.get(name, ())
            or digest in POLA_102_BASE_PAYLOAD.get(name, ())
            or digest in POLA104_PARENT_PAYLOAD.get(name, ())
            or digest in POLA104_UPGRADE_PAYLOAD.get(name, ())
            or digest in POLA99_PROMOTION_PARENT_PAYLOAD.get(name, ())
            or digest in POLA_100_BASE_PAYLOAD.get(name, ())
            or digest in DRAFT41_PAYLOAD.get(name, ()) or digest in PREVIEW_024_PAYLOAD.get(name, ())
            or digest in POLA94_PREVIEW_PAYLOAD.get(name, ())
            or digest in PROMOTION_PARENT_PAYLOAD.get(name, ())
            or digest in MATH_PAPER_PARENT_PAYLOAD.get(name, ())
            or digest in POLA96_PROMOTION_PAYLOAD.get(name, ())
            or digest in PREVIEW_026_TRAJECTORY_PAYLOAD.get(name, ())
            or digest in PREVIEW_027_INTAKE_PAYLOAD.get(name, ())
            or digest in POLA99_UPGRADE_PAYLOAD.get(name, ())):
        return "legacy"
    return "foreign"


def _uniform_lf(data: bytes) -> bytes | None:
    # Treat a uniform LF/CRLF conversion as equivalent, not mixed EOL or edits.
    if b'\r' not in data:
        return data
    lf = data.replace(b'\r\n', b'\n')
    if b'\r' not in lf and data == lf.replace(b'\n', b'\r\n'):
        return lf
    return None


def _text_digest(data: bytes) -> str:
    lf = _uniform_lf(data)
    return sha256(data if lf is None else lf).hexdigest()


def _version(value):
    try:
        from packaging.version import InvalidVersion, Version
    except ModuleNotFoundError:
        return None  # A source checkout may not have the advisory dependency yet.

    try:
        return Version(value) if isinstance(value, str) else None
    except InvalidVersion:
        return None


def _plugin_files(plugin):
    result = {}
    for name in FILES:
        path = child(plugin, name)
        if path.is_file():
            result[name] = path.read_bytes()
        elif path.exists():
            raise LifecycleError(f'modified or foreign plugin file: {path}')
    return result


def _receipt_filename(name):
    # Older versions may list retired modules, but never paths, case aliases,
    # or Windows device names. Only current FILES are lifecycle-managed.
    return (name in FILES or
            (re.fullmatch(r'[a-z_][a-z0-9_]*\.py', name) is not None
             and not re.fullmatch(r'(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\.py', name)))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _plugin_receipt(path):
    try:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(mode):
            raise LifecycleError(f'not a regular Evolis plugin version receipt: {path}')
        record = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise LifecycleError(f'could not read Evolis plugin version receipt: {path}') from exc
    if (not isinstance(record, dict) or record.keys() != {'schema', 'version', 'files'}
            or record['schema'] != 'evolis.plugin-version/v1' or _version(record['version']) is None
            or not isinstance(record['files'], dict) or not {'plugin.yaml', '__init__.py'} <= record['files'].keys()
            or not all(_receipt_filename(name) and isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest)
                       for name, digest in record['files'].items())):
        raise LifecycleError(f'unrecognized Evolis plugin version receipt: {path}')
    return record


def _payload_states(installed, shipped, receipt):
    return {name: payload_state(name, installed[name], data, receipt) if name in installed else 'missing'
            for name, data in shipped.items()}


def _write_plugin_receipt(plugin, installed_version):
    if _version(installed_version) is None:
        raise LifecycleError('cannot write Evolis plugin version receipt: package version is unknown or invalid')
    path = child(plugin, PLUGIN_RECEIPT)
    previous = _plugin_receipt(path)
    # Record package bytes, not arbitrary on-disk content. Uniform EOL
    # conversions have the same digest as the package bytes.
    record = {'schema': 'evolis.plugin-version/v1', 'version': installed_version,
              'files': {name: _text_digest(payload_bytes(name)) for name in FILES}}
    try:
        if previous != record:
            atomic_write(path, (json.dumps(record, sort_keys=True) + '\n').encode('utf-8'))
    except OSError as exc:
        raise LifecycleError(f'could not write Evolis plugin version receipt: {path}: {exc}') from exc


def _older_plugin(home, current):
    plugin = child(child(home, 'plugins'), PLUGIN_ID)
    record = _plugin_receipt(child(plugin, PLUGIN_RECEIPT))
    installed = _plugin_files(plugin)
    if not {'plugin.yaml', '__init__.py'} <= installed.keys():
        return None
    shipped = {name: payload_bytes(name) for name in FILES}
    states = set(_payload_states(installed, shipped, record).values())
    if 'legacy' not in states or 'foreign' in states:
        return None
    if record is not None:
        previous = _version(record['version'])
        return str(previous) if previous < current else None

    # Pre-receipt releases all used plugin.yaml version 0.1.0. Identify these
    # release-era payloads by the exact shipped entry, never by the YAML version.
    entry = sha256(installed['__init__.py']).hexdigest()
    for release, digests in (('0.2.4', PREVIEW_024_PAYLOAD['__init__.py']),
                             ('0.2.5', PROMOTION_PARENT_PAYLOAD['__init__.py'][2:]),
                             ('0.2.6', PREVIEW_026_TRAJECTORY_PAYLOAD['__init__.py']),
                             ('0.2.7', PREVIEW_027_INTAKE_PAYLOAD['__init__.py'])):
        if entry in digests and _version(release) < current:
            return release + '-era payload'
    return None


def _older_workflows(home, current):
    asset_dir = child(home, 'evolis')
    if not asset_dir.is_dir():
        return []
    from .asset_install import MANIFEST, _bytes, _catalog, _decode, _references
    from .workflow import WorkflowLoadError, read_workflow_definition

    manifest = _bytes(child(asset_dir, MANIFEST))
    if manifest is None:
        return []
    record, catalog = _decode(manifest), _catalog()

    def stale(kind, name):
        entry, shipped = record[kind].get(name), catalog[kind].get(name)
        if entry is None or shipped is None or entry['customized']:
            return None
        previous = _version(entry['version'])
        if previous is None or previous >= current:
            return None
        installed = _bytes(child(child(home, kind), name + '.yaml'))
        if (installed is not None and sha256(installed).hexdigest() == entry['sha256']
                and _text_digest(installed) != _text_digest(shipped)):
            return previous
        return None

    result = []
    for name, entry in sorted(record['workflow'].items()):
        try:
            if name not in catalog['workflow'] or entry['customized']:
                continue
            raw = _bytes(child(child(home, 'workflow'), name + '.yaml'))
            if raw is None or sha256(raw).hexdigest() != entry['sha256']:
                continue
            versions = [stale('workflow', name)]
            versions.extend(stale('task', key) for key in _references(read_workflow_definition(home, name)))
            older = sorted({version for version in versions if version is not None})
            if older:
                result.append((name, ', '.join(map(str, older))))
        except (LifecycleError, WorkflowLoadError, OSError, ValueError, RuntimeError):
            continue
    return result


def profile_drift(home: Path, name: str, running_version: str) -> tuple[str, ...]:
    """Read-only, best-effort advice for a managed Profile, never a repair."""
    current = _version(running_version)
    if current is None:
        return ()
    try:
        validate_managed_name(name)
        if home.name != name or home.parent.name != 'profiles' or home.resolve() != home or not is_managed(home):
            return ()
    except (OSError, ValueError, RuntimeError):
        return ()
    plugin, workflows = None, []
    try:
        plugin = _older_plugin(home, current)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        pass
    try:
        workflows = _older_workflows(home, current)
    except (LifecycleError, OSError, ValueError, RuntimeError):
        pass
    if not plugin and not workflows:
        return ()
    older = ([f'plugin ({plugin})'] if plugin else []) + [f'assets for {key} ({version})' for key, version in workflows]
    install = f'evolis install --profile {name}'
    commands = ([install] if plugin else []) + [f'{install} --upgrade-asset {key}' for key, _ in workflows]
    return (f'WARNING: Evolis CLI {current} is newer than Profile {name}: {"; ".join(older)}.',
            *commands, 'Then restart the Hermes session to load the updated plugin and assets.')


class LifecycleError(Exception):
    """Invalid or unsafe installation state."""


def config_mapping(cfg: dict, key: str) -> dict:
    value = cfg.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise LifecycleError(f"{key} must be a mapping")
    return value


def config_list(value, path: str, *, scalar_name: bool = False) -> list | None:
    if value is None:
        return None
    # Hermes config set on older builds can persist a quoted list literal.
    if isinstance(value, str):
        if value.strip().startswith("["):
            try:
                value = literal_eval(value.strip())
            except (SyntaxError, ValueError) as exc:
                raise LifecycleError(f"{path} must be a list") from exc
        elif scalar_name:
            return [value]
    if not isinstance(value, list):
        raise LifecycleError(f"{path} must be a list")
    return value


def child(parent: Path, name: str) -> Path:
    path = parent / name
    if path.is_symlink() or path.resolve() != path:
        raise LifecycleError(f"refusing redirected path: {path}")
    return path


def atomic_write(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    with NamedTemporaryFile(dir=path.parent, prefix=".evolis-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            if mode is not None:
                temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def resolve_root(python: Path, env: dict[str, str] | None = None) -> Path:
    code = (
        "import json; from hermes_constants import get_default_hermes_root; "
        "from hermes_cli.plugins_context import PluginContext; "
        "assert callable(PluginContext.inject_message); "
        "print(json.dumps(str(get_default_hermes_root().resolve())))"
    )
    result = subprocess.run([str(python), "-I", "-c", code], capture_output=True,
                            encoding="utf-8", errors="replace", env=env)
    if result.returncode:
        raise LifecycleError("HERMES_PYTHON must point to a compatible Hermes runtime")
    try:
        root = Path(json.loads(result.stdout.splitlines()[-1]))
    except (IndexError, ValueError, TypeError) as exc:
        raise LifecycleError("could not resolve Hermes data root") from exc
    if not root.is_absolute() or root.parent == root:
        raise LifecycleError("invalid Hermes data root")
    return root.resolve()


class Installation:
    def __init__(self, root: Path, python: Path, profile: str = DEFAULT_PROFILE, *, running_version=None):
        validate_managed_name(profile)
        self.python = python
        self.root = root.resolve()
        self.name = profile
        self.running_version = running_version
        self.home = child(child(self.root, "profiles"), profile)
        self.marker = child(self.home, OWNER_FILE)
        self.config = child(self.home, "config.yaml")
        self.plugin = child(child(self.home, "plugins"), PLUGIN_ID)

    def profile(self) -> tuple[str, str]:
        if not self.home.exists():
            return "MISSING", str(self.home)
        if not is_managed(self.home):
            return "CONFLICT", "existing profile is not managed by Evolis; left untouched"
        if not self.config.exists():
            return "MISSING", "managed profile config.yaml is missing"
        if not self.config.is_file():
            return "CONFLICT", "profile config.yaml is not a file"
        return "OK", str(self.home)

    def ensure_profile(self) -> None:
        if not self.home.exists():
            env = {**os.environ, "HERMES_HOME": str(self.root)}
            # A local install must not be redirected by the invoking TUI's attach URL.
            env.pop("HERMES_TUI_GATEWAY_URL", None)
            command = [str(self.python), "-I", "-m", "hermes_cli.main", "--profile", "default",
                       "profile", "create"]
            options = subprocess.run([*command, "--help"], env=env, check=True,
                                     stdout=subprocess.PIPE).stdout
            modern = b"--no-credentials" in options
            if modern and not os.path.lexists(self.root / 'config.yaml'):
                subprocess.run([*command, self.name, "--no-alias", "--no-credentials", "--no-skills"],
                               env=env, check=True)
                self.mark_profile()
            else:
                self.create_isolated_profile(command, env, no_credentials=modern)

        if not self.config.exists():
            atomic_write(self.config, b"{}\n")

    def mark_profile(self) -> None:
        if not self.home.is_dir() or self.home.resolve() != self.home or self.marker.exists():
            raise LifecycleError("Hermes did not create the expected dedicated profile")
        with self.marker.open("xb") as stream:
            stream.write(OWNER)

    def create_isolated_profile(self, command: list[str], env: dict[str, str], *, no_credentials=False) -> None:
        # Fresh-create can seed model settings from default independently of auth.
        # Never offer it the live default config as a seed.
        self.home.parent.mkdir(parents=True, exist_ok=True)
        # Hermes folds any descendant of its native data root back to that root.
        # Stage beside it, not underneath it; retain a same-volume atomic rename.
        with TemporaryDirectory(prefix=".evolis-bootstrap-", dir=self.root.parent) as temp:
            staging = Path(temp).resolve()
            isolated = {**env, "HERMES_HOME": str(staging)}
            # Check isolation and launch in the same interpreter. A mismatch
            # must exit before importing or running the CLI, never as a retry.
            code = """\
import runpy, sys
from pathlib import Path
from hermes_constants import get_default_hermes_root
expected = Path(sys.argv.pop(1))
if get_default_hermes_root().resolve() != expected:
    sys.exit('Hermes did not honor isolated profile creation')
from hermes_cli.plugins_context import PluginContext
if not callable(PluginContext.inject_message):
    sys.exit('HERMES_PYTHON must point to a compatible Hermes runtime')
runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)
"""
            flags = ['--no-alias', '--no-skills']
            if no_credentials:
                flags.append('--no-credentials')
            subprocess.run([*command[:2], '-c', code, str(staging), *command[4:], self.name,
                            *flags], env=isolated, check=True)
            created = Installation(staging, self.python, self.name)
            created.mark_profile()
            if self.home.exists() or self.home.is_symlink():
                raise LifecycleError("dedicated profile appeared during creation; left untouched")
            created.home.rename(self.home)

    def default_model(self) -> dict[str, str]:
        """Allowlist scalar selection fields; do not copy the model block or credentials."""
        path = child(self.root, 'config.yaml')
        try:
            config = YAML(typ='safe').load(path.read_text(encoding='utf-8-sig')) if path.is_file() else None
        except (UnicodeError, YAMLError) as exc:
            raise LifecycleError('could not parse the default Profile model configuration') from exc
        raw = config.get('model') if isinstance(config, dict) else None
        model = (raw.get('default') or raw.get('model')) if isinstance(raw, dict) else raw
        if not isinstance(model, str) or not model.strip():
            raise LifecycleError('the default Profile has no configured model to inherit')
        selected = {'default': str(model)}
        if isinstance(raw, dict) and isinstance(raw.get('provider'), str) and raw['provider'].strip():
            selected['provider'] = str(raw['provider'])
        return selected

    def seed_model(self, selection: dict[str, str]) -> bool:
        if self.profile()[0] != 'OK':
            raise LifecycleError('model selection requires a managed Profile')
        yaml, config, _ = self.read_config()
        if config.get('model') not in (None, '', {}):
            return False
        config['model'] = selection
        text = StringIO()
        yaml.dump(config, text)
        atomic_write(self.config, text.getvalue().encode('utf-8'))
        return True

    def _payload_plan(self):
        if self.plugin.exists() and not self.plugin.is_dir():
            raise LifecycleError(f'not a plugin directory: {self.plugin}')
        receipt = _plugin_receipt(child(self.plugin, PLUGIN_RECEIPT))
        shipped = {name: payload_bytes(name) for name in FILES}
        states = _payload_states(_plugin_files(self.plugin), shipped, receipt)
        for name, state in states.items():
            if state == 'foreign':
                raise LifecycleError(f'modified or foreign plugin file: {self.plugin / name}')
        return shipped, states

    def payload(self) -> tuple[str, str]:
        try:
            _, states = self._payload_plan()
        except LifecycleError as exc:
            return "CONFLICT", str(exc)
        missing = [name if state == 'missing' else f'{name} (upgrade required)'
                   for name, state in states.items() if state != 'current']
        return ("MISSING", ", ".join(missing)) if missing else ("OK", str(self.plugin))

    def copy_payload(self) -> None:
        shipped, states = self._payload_plan()
        self.plugin.mkdir(parents=True, exist_ok=True)
        for name, state in states.items():
            if state == 'current':
                continue
            path = child(self.plugin, name)
            data = shipped[name]
            if state == 'missing':
                with path.open("xb") as stream:
                    stream.write(data)
            else:
                atomic_write(path, data)

    def remove_payload(self) -> None:
        self._payload_plan()
        for name in FILES:
            child(self.plugin, name).unlink(missing_ok=True)
        child(self.plugin, PLUGIN_RECEIPT).unlink(missing_ok=True)
        # Never remove a whole directory: user additions and caches are not ours.

    def read_config(self):
        yaml = YAML()
        yaml.preserve_quotes = True
        cfg = yaml.load(self.config.read_text(encoding="utf-8-sig")) if self.config.exists() else {}
        cfg = {} if cfg is None else cfg
        if not isinstance(cfg, dict):
            raise LifecycleError("profile config must be a mapping")
        plugins = cfg.get("plugins", {})
        if not isinstance(plugins, dict):
            raise LifecycleError("plugins config must be a mapping")
        for key in ("enabled", "disabled"):
            if not isinstance(plugins.get(key, []), list):
                raise LifecycleError(f"plugins.{key} must be a list")
        entries = plugins.get("entries", {})
        if not isinstance(entries, dict) or not isinstance(entries.get(PLUGIN_ID, {}), dict):
            raise LifecycleError("plugins.entries.evolis must be a mapping")
        return yaml, cfg, plugins

    def update_config(self, key: str, install: bool) -> None:
        yaml, cfg, plugins = self.read_config()
        if key == "plugin_enabled":
            enabled = plugins.get("enabled", [])
            if (PLUGIN_ID in enabled) == install:
                return
            if install:
                cfg.setdefault("plugins", {}).setdefault("enabled", []).append(PLUGIN_ID)
            else:
                plugins["enabled"][:] = [name for name in enabled if name != PLUGIN_ID]
        elif key == "cli_toolset":
            toolsets = config_mapping(cfg, "platform_toolsets")
            cli = config_list(toolsets.get("cli"), "platform_toolsets.cli")
            if (cli is not None and PLUGIN_ID in cli) == install:
                return
            # Detach YAML aliases before editing a list that may be shared with
            # another platform. Preserve comments and existing toolset order.
            cli = deepcopy(cli) if cli is not None else ["hermes-cli"]
            if install:
                cli.append(PLUGIN_ID)
            else:
                for index in reversed(range(len(cli))):
                    if cli[index] == PLUGIN_ID:
                        del cli[index]
            toolsets["cli"] = cli
            cfg["platform_toolsets"] = toolsets
        else:
            entry = plugins.get("entries", {}).get(PLUGIN_ID, {})
            if install and entry.get(PERMISSION) is not True:
                cfg.setdefault("plugins", {}).setdefault("entries", {}).setdefault(PLUGIN_ID, {})[PERMISSION] = True
            elif not install and entry.get(PERMISSION) is True:
                del entry[PERMISSION]
                if not entry:
                    del plugins["entries"][PLUGIN_ID]
            else:
                return
        text = StringIO()
        yaml.dump(cfg, text)
        atomic_write(self.config, text.getvalue().encode("utf-8"))

    def enabled(self) -> tuple[str, str]:
        _, _, plugins = self.read_config()
        if PLUGIN_ID in plugins.get("disabled", []):
            return "CONFLICT", "evolis is explicitly disabled in plugins.disabled"
        return ("OK" if PLUGIN_ID in plugins.get("enabled", []) else "MISSING", "plugins.enabled[evolis]")

    def cli_toolset(self) -> tuple[str, str]:
        # Native Ink reads platform_toolsets.cli, not the legacy top-level toolsets.
        _, cfg, plugins = self.read_config()
        key = "platform_toolsets.cli"
        cli = config_list(config_mapping(cfg, "platform_toolsets").get("cli"), key) or []
        disabled = config_list(config_mapping(cfg, "agent").get("disabled_toolsets"),
                               "agent.disabled_toolsets", scalar_name=True) or []
        if any(str(name).strip() == PLUGIN_ID for name in disabled):
            return "CONFLICT", "evolis is explicitly disabled in agent.disabled_toolsets"
        if PLUGIN_ID in cli:
            return "OK", f"{key}[{PLUGIN_ID}]"
        # Hermes records plugin toolsets offered by its picker. For an active
        # plugin, absence from the selection after it was offered is an opt-out.
        known = config_list(config_mapping(cfg, "known_plugin_toolsets").get("cli"),
                            "known_plugin_toolsets.cli") or []
        if PLUGIN_ID in known and PLUGIN_ID in plugins.get("enabled", []):
            return "CONFLICT", "evolis is known in known_plugin_toolsets.cli but not selected in platform_toolsets.cli"
        return "MISSING", f"{key}[{PLUGIN_ID}]"

    def injection(self) -> tuple[str, str]:
        _, _, plugins = self.read_config()
        entry = plugins.get("entries", {}).get(PLUGIN_ID, {})
        key = f"plugins.entries.{PLUGIN_ID}.{PERMISSION}"
        if PERMISSION not in entry:
            return "MISSING", key
        return ("OK", key) if entry[PERMISSION] is True else ("CONFLICT", f"{key} is explicitly not true")

    def data(self) -> tuple[str, str]:
        missing = []
        for name in DATA:
            path = child(self.home, name)
            if not path.exists():
                missing.append(name)
            elif not path.is_dir():
                return "CONFLICT", f"not a data directory: {path}"
        return ("MISSING", ", ".join(missing)) if missing else ("OK", ", ".join(DATA))

    def ensure_data(self) -> None:
        for name in DATA:
            child(self.home, name).mkdir(exist_ok=True)


@dataclass(frozen=True)
class Component:
    name: str
    check: Callable
    install: Callable
    uninstall: Callable | None = None  # None means retain on uninstall.


COMPONENTS = (
    Component("profile", Installation.profile, Installation.ensure_profile),
    Component("plugin_entry", Installation.payload, Installation.copy_payload, Installation.remove_payload),
    Component("plugin_enabled", Installation.enabled,
              lambda i: i.update_config("plugin_enabled", True), lambda i: i.update_config("plugin_enabled", False)),
    Component("cli_toolset", Installation.cli_toolset,
              lambda i: i.update_config("cli_toolset", True), lambda i: i.update_config("cli_toolset", False)),
    Component("message_injection", Installation.injection,
              lambda i: i.update_config("message_injection", True), lambda i: i.update_config("message_injection", False)),
    Component("data_directories", Installation.data, Installation.ensure_data),
)


def inspect(target: Installation) -> dict[str, tuple[str, str]]:
    result = {}
    for component in COMPONENTS:
        try:
            result[component.name] = component.check(target)
        except (OSError, ValueError, YAMLError, LifecycleError) as exc:
            result[component.name] = ("CONFLICT", str(exc))
        if component.name == "profile" and result["profile"][0] == "CONFLICT":
            break
    return result


def inherit_model(target: Installation) -> int:
    status, _ = target.profile()
    if status == 'CONFLICT':
        return lifecycle('install', target)
    existing = target.read_config()[1].get('model')
    selection = target.default_model() if existing in (None, '', {}) else None
    result = lifecycle('install', target)
    if not result:
        print('Inherited the default Profile model selection.' if selection and target.seed_model(selection)
              else 'Kept the target Profile model selection.')
    return result


def lifecycle(command: str, target: Installation) -> int:
    before = inspect(target)
    conflict = any(status == "CONFLICT" for status, _ in before.values())
    if command == "install" and not conflict:
        for component in COMPONENTS:
            if before[component.name][0] == "MISSING":
                component.install(target)
    elif command == "uninstall" and not conflict and target.marker.is_file():
        for component in reversed(COMPONENTS):
            if component.uninstall is not None:
                component.uninstall(target)
    after = inspect(target) if command != "doctor" and not conflict else before
    if command == 'doctor' or (command == 'install' and all(status == 'OK' for status, _ in after.values())):
        from .updates import package_version

        version = target.running_version if target.running_version is not None else package_version()
        if command == 'install':
            _write_plugin_receipt(target.plugin, version)
        else:
            for line in profile_drift(target.home, target.name, version):
                print(line, file=sys.stderr)
    for component in COMPONENTS:
        status, detail = after.get(component.name, ("SKIPPED", "profile is not managed"))
        if command == "uninstall" and not conflict:
            if component.uninstall is None and status == "OK":
                status = "RETAINED"
            elif component.uninstall is not None and status == "MISSING":
                status = "ABSENT"
        print(f"{status:9} {component.name}: {detail}")
    if command == "uninstall":
        return int(conflict or any(after[c.name][0] != "MISSING" for c in COMPONENTS if c.uninstall))
    return int(any(status != "OK" for status, _ in after.values()))
