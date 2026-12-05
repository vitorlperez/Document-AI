# Licença enterprise (`ee/`)

O núcleo self-host (este guia) é completo para uso interno: login local, conectores, busca e agente.

O diretório `backend/ee/` já vai na imagem e abriga recursos sob licença comercial (por exemplo SSO e teto de
assentos por licença). **Em breve:** hoje a licença ainda não é lida na inicialização e nenhum recurso `ee/` está ativo
(`/meta/edition` devolve `ee_features: []`). Esta página será atualizada quando a ativação por licença for liberada;
até lá, nenhuma variável de ambiente de licença é necessária ou reconhecida.
