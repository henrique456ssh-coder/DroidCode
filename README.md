# DroidCode

Agente de programação para o terminal, com edição por diff, aprovação de ferramentas, streaming e retomada de sessão. Roda em um processo Python e usa subprocessos para os comandos solicitados. As dependências Python são distribuídas em wheels de código puro.

## Instalação no Termux

Use Python 3.11 ou superior em uma instalação atual do Termux.

```sh
pkg update
pkg install python python-pip git ripgrep
cd "$HOME"
git clone https://github.com/henrique456ssh-coder/DroidCode.git
cd DroidCode
python -m pip install .
droidcode doctor
```

No seu projeto, abra o agente com `droidcode chat --root ~/projetos/meu-app`. Configure a chave conforme a seção abaixo.

Se quiser editar o próprio DroidCode, use `python -m pip install -e .` dentro do clone.

## Chave, endpoint e modelo

A configuração inicial usa OpenRouter com `openai/gpt-5-mini`. O modelo é faturado conforme a tabela do provedor. Se quiser escolher outro, informe um modelo que aceite chamadas de ferramentas. Carregue a chave na sessão atual do Bash com entrada oculta.

```bash
read -rsp 'Chave da API: ' DROIDCODE_API_KEY
printf '\n'
export DROIDCODE_API_KEY
droidcode doctor
```

Grave valores não secretos com `droidcode config set`. As variáveis `DROIDCODE_BASE_URL`, `DROIDCODE_MODEL` e `DROIDCODE_ROOT` têm precedência sobre o TOML. A chave fica na variável `DROIDCODE_API_KEY`. Flags como `--root` têm precedência sobre a configuração da sessão.

| Serviço | `base_url` | Valor de `model` |
| --- | --- | --- |
| OpenRouter | `https://openrouter.ai/api/v1` | ID do catálogo, por exemplo `openai/gpt-5-mini` |
| OpenAI ou gateway compatível | `https://api.openai.com/v1` ou a URL do gateway | ID de geração com suporte a Chat Completions e ferramentas |
| Gemini | `https://generativelanguage.googleapis.com/v1beta/openai/` | ID Gemini habilitado para a chave, com suporte a ferramentas |
| llama.cpp | `http://127.0.0.1:8080/v1` | Alias do servidor ou ID retornado por `/v1/models` |

Para Gemini e outros endpoints que recusam métricas no stream, use `droidcode config set stream_usage false`. Em llama.cpp, use um servidor `llama-server` já existente, configurado com um template de chat com ferramentas e `--jinja` conforme a versão. O DroidCode se conecta a esse servidor opcional. Para um endpoint local sem autenticação, use `unset DROIDCODE_API_KEY` antes de iniciar o agente.

```bash
droidcode config set base_url https://openrouter.ai/api/v1
droidcode config set model openai/gpt-5-mini
droidcode config set root "$HOME/projetos"
droidcode config set context_tokens 32000
droidcode config show
```

Ao deixar `root` vazia, o programa usa a raiz Git mais próxima ou o diretório atual. Se a raiz for um repositório, coloque o seu `AGENT.md` nela. Ele é relido a cada turno e inserido de novo depois da compactação. O `AGENT.md` deste pacote serve de exemplo.

Se um projeto estiver no armazenamento compartilhado, conceda acesso com `termux-setup-storage` e informe `--shared --root "$HOME/storage/shared/caminho"`. A disponibilidade de links simbólicos, permissões de execução e operações Git depende do armazenamento Android. Guarde o código do DroidCode no diretório privado do Termux.

## Uso

```sh
cd ~/projetos/meu-app
droidcode chat
droidcode chat --mode plan
droidcode run --mode plan "Planeje como adicionar paginação à API"
printf '%s\n' 'Liste os pontos de entrada deste projeto' | droidcode --print --mode plan
droidcode --print "Mostre os arquivos Python na raiz"
```

O `droidcode chat` abre com o mascote pixelado ao lado do nome, do modo e do modelo. Em uma sessão interativa, `/help` lista os atalhos.

Em `run` e `--print`, o stdout recebe a resposta final e stderr recebe erros. Pedidos de aprovação pendentes retornam uma negação estruturada ao modelo. Escolha `--mode auto` explicitamente se quiser permitir as ações automáticas em um script.

| Comando | Efeito |
| --- | --- |
| `/compact` | Compacta o histórico agora |
| `/clear` | Abre uma sessão nova e deixa a antiga disponível |
| `/cost` | Mostra tokens, estimativas e custo informado ou configurado |
| `/model [id]` | Mostra ou troca o modelo nesta sessão |
| `/mode [ask\|plan\|auto]` ou Alt+M | Seleciona ou alterna o modo |
| `/resume [número ou ID]` | Lista ou retoma sessões desta raiz |
| `/tool [número]` | Lista ou expande o resultado de uma chamada do último turno |
| `/exit` | Encerra |

Use `droidcode chat --resume ID` para reabrir diretamente. Ctrl+C cancela a operação atual. Um segundo Ctrl+C em até 1,5 segundo encerra. Em tela pequena, use `/mode` se a tecla Alt não estiver disponível. `NO_COLOR=1 droidcode chat` desativa a cor.

## Permissões

| Modo | Comportamento |
| --- | --- |
| `ask` | Lê dentro da raiz. Pede confirmação para escrever, editar e executar shell fora da allowlist |
| `plan` | Expõe ferramentas de leitura restritas à raiz e encerra o turno com um plano Markdown |
| `auto` | Aprova edições dentro da raiz e comandos simples de alcance verificável. Comandos de alcance incerto e ações protegidas pedem confirmação |

Aprovações aceitam `s` uma vez, `a` sempre quando disponível, `n` para negar e `e` para editar um comando e revisar a nova proposta. `git_commit` sempre pede aprovação e usa o índice existente. `git push`, remoções, elevação de privilégio e acesso fora da raiz também pedem confirmação. Uma edição externa pede primeiro acesso para preparar o diff e depois aprovação para gravar. `--shared` libera o tipo de armazenamento e mantém a aprovação por caminho quando ele está fora da raiz.

A allowlist usa glob por meio de `fnmatch`. Estes comandos registram as permissões de exemplo.

```bash
droidcode config allow 'git status'
droidcode config allow 'pytest *'
```

Equivalentemente, configure `allow = ["git status", "pytest *"]` em `~/.droidcode/config.toml`. As regras desse formato confiam no comando no diretório do projeto ativo. A opção `a` grava uma regra literal para a ferramenta e o caminho do arquivo ou para o comando e seu diretório. A sintaxe de shell composta, saídas da raiz e ações protegidas continuam exigindo uma decisão específica.

O Bash roda com os privilégios do usuário do Termux. A aprovação de um comando de alcance incerto pode permitir acesso a arquivos fora da raiz. Confira o comando e o repositório antes de autorizar. Testes, executáveis locais e hooks de commit podem executar código do projeto. O processo filho preserva `PATH` e `PREFIX` e recebe um ambiente sem as chaves do DroidCode.

## Contexto e estado

O agente estima tokens sobre a requisição completa e compacta ao ultrapassar 75% do limite configurado. Mantém a solicitação atual, grupos recentes de chamadas e resultados que caibam, caminhos alterados pelas ferramentas de arquivo e a lista de tarefas. Na compactação, cria um resumo de diálogo e metadados. Se o provedor falhar, usa um resumo local por extração.

As sessões ficam em `~/.droidcode/sessions/*.jsonl`. A compactação retira saídas brutas da janela ativa, enquanto o diário local conserva os eventos anteriores. O log de auditoria fica em `~/.droidcode/logs/`. Ele registra caminhos quando aplicável, hashes para comandos e resultados estruturados da auditoria. O processo grava o estado local em arquivos privados. O modelo recebe o contexto do repositório e as saídas de ferramentas necessárias para o turno.

`/cost` usa o custo de uso do provedor quando existir. Para estimar manualmente, configure `input_usd_per_million` e `output_usd_per_million` para o modelo em uso. Quando faltar telemetria de tokens, a estimativa usa o tamanho da requisição e resposta. Configure `bash_timeout`, `request_timeout` e `max_iterations` conforme a capacidade do aparelho e do provedor. O timeout de rede limita a inatividade por operação HTTP, enquanto o de Bash limita o tempo total do comando.

## Ferramentas

| Ferramentas | Detalhes |
| --- | --- |
| `read_file` | Linhas numeradas, `offset` a partir de 1 e `limit` padrão de 200 |
| `write_file`, `edit_file`, `multi_edit` | UTF-8 até 8 MiB, snapshot com verificação de conflito e troca atômica. Substituições respeitam correspondência exata, inclusive CRLF |
| `bash` | Sem stdin interativo, captura separada, timeout, cancelamento por grupo e detecção de prompts comuns de senha |
| `ls`, `tree`, `glob`, `grep` | Descoberta com .gitignore e busca regex com ripgrep. Em grep, `-i`, `-A` e `-B` são chaves JSON |
| `git_status`, `git_diff`, `git_log`, `git_commit` | Operações na raiz Git. Commit exige aprovação |
| `todo_write` | Atualiza a barra de tarefas e grava a lista na sessão |
| `web_fetch` | HTTP(S) público, conversão básica de HTML para Markdown, validação de DNS e redirecionamentos |
| `task` | Exploração no mesmo processo, orçamento próprio, sem histórico do agente pai, com ferramentas somente de leitura. Entrega só o resumo ao pai |

Todos os schemas têm propriedades obrigatórias, tipos, limites e rejeição de campos extras. Campos opcionais na operação aceitam `null` no JSON. A validação local é sempre aplicada. Ative `droidcode config set wire_strict true` se o endpoint aceitar o atributo `strict` da API OpenAI. Saídas grandes são truncadas com `[...truncado, use offset/limit]`.

## Validação

Execute `python -m unittest discover -s tests -v` para a suíte local. Veja [TESTES_MANUAIS.md](TESTES_MANUAIS.md) para conferir o teclado do aparelho, armazenamento e o provedor escolhido.

## Referências

- [Termux Python pip](https://github.com/termux/termux-packages/blob/master/packages/python-pip/build.sh)
- [Modelo inicial no OpenRouter](https://openrouter.ai/openai/gpt-5-mini)
- [Compatibilidade OpenAI no Gemini](https://ai.google.dev/gemini-api/docs/openai)
- [Servidor llama.cpp](https://github.com/ggml-org/llama.cpp/tree/master/tools/server)
